import re
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import time_machine
from posthog.test.base import _create_event, _create_person, flush_persons_and_events, snapshot_clickhouse_queries
from unittest.mock import patch

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import OperationalError
from django.forms.models import model_to_dict
from django.test import override_settings

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    ActionsNode,
    ExperimentEventExposureConfig,
    ExperimentExposureCriteria,
    ExperimentExposureHealthCheckKey,
    ExperimentExposureHealthCheckStatus,
    ExperimentExposureHealthFindingActionKind,
    ExperimentExposureHealthFindingCode,
    ExperimentExposureHealthFindingSeverity,
    ExperimentExposureQuery,
    ExperimentWarehouseNativeExposureConfig,
    ExperimentWarehouseNativeRowsLeftOut,
    HogQLQueryResponse,
    MultipleVariantHandling,
)

from posthog.hogql.direct_sql.adapter import DirectQueryTimeoutError
from posthog.hogql.query import execute_hogql_query

from posthog.api.query_access_check import denied_query_resources
from posthog.clickhouse.query_tagging import AccessMethod, tags_context
from posthog.constants import AvailableFeature
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.hogql_queries.utils.breakdowns import BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_OTHER_STRING_LABEL
from posthog.models import OrganizationMembership
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.user import User
from posthog.shared_link_user import SharedLinkUser
from posthog.test.persons import create_group_type_mapping
from posthog.test.test_journeys import journeys_for

from products.access_control.backend.facade.api import upsert_property_access_control
from products.access_control.backend.facade.contracts import PropertyAccessLevel, UpsertPropertyAccessControlInput
from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.event_definitions.backend.models import PropertyDefinition
from products.experiments.backend.hogql_queries import MULTIPLE_VARIANT_KEY
from products.experiments.backend.hogql_queries.experiment_exposures_query_runner import ExperimentExposuresQueryRunner
from products.experiments.backend.hogql_queries.exposure_query_logic import EXPERIMENT_EXPOSURE_EVENT
from products.experiments.backend.hogql_queries.test.experiment_query_runner.base import ExperimentQueryRunnerBaseTest
from products.experiments.backend.hogql_queries.test.experiment_query_runner.utils import (
    create_standard_group_test_events,
)
from products.experiments.backend.test.utils import EXPERIMENT_EXPOSURE_EVENT_CUTOFF, override_exposure_event_cutoff
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.warehouse_sources.backend.facade.models import ExternalDataSource

from ee.billing.quota_limiting import QuotaLimitingCaches, QuotaResource, add_limited_team_tokens

LEAVES_OUT_TEST_ACCOUNTS = {"key": "email", "value": "@example.com", "operator": "not_icontains", "type": "person"}
KEEPS_MATCHING_USERS = {"key": "email", "value": "@example.org", "operator": "icontains", "type": "person"}
HOGQL_FILTER = {"key": "not(person.properties.email ilike '%@example.com')", "type": "hogql"}
LATER = "2024-01-07T12:00:00Z"


@override_settings(IN_UNIT_TESTING=True)
class TestExperimentExposuresQueryRunner(ExperimentQueryRunnerBaseTest):
    snapshot_replace_all_numbers = True

    def setUp(self):
        super().setUp()
        self.feature_flag = self.create_feature_flag()
        self.experiment = self.create_experiment(
            feature_flag=self.feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 7),
        )

    def _null_multivariate_query(self) -> ExperimentExposureQuery:
        # Boolean flags serialize filters with "multivariate": null — present but None,
        # which .get("multivariate", {}) does not guard against.
        flag_dict = model_to_dict(self.feature_flag)
        flag_dict["filters"] = {**flag_dict["filters"], "multivariate": None}
        return ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=flag_dict,
            holdout=None,
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=None,
        )

    def test_handles_null_multivariate_in_flag_filters(self):
        # The setUp experiment is stopped: a flag simplified to boolean after the
        # experiment ended degrades to an empty variants list, not an error.
        runner = ExperimentExposuresQueryRunner(team=self.team, query=self._null_multivariate_query())

        self.assertEqual(runner.variants, [])

    def test_null_multivariate_raises_for_running_experiment(self):
        self.experiment.end_date = None
        self.experiment.save()

        with self.assertRaises(ValidationError) as ctx:
            ExperimentExposuresQueryRunner(team=self.team, query=self._null_multivariate_query())

        self.assertIn("has no variants", str(ctx.exception))

    def _warehouse_native_query(self, connection_id: str) -> ExperimentExposureQuery:
        return ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=None,
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=ExperimentExposureCriteria(
                exposure_config=ExperimentWarehouseNativeExposureConfig(
                    connection_id=connection_id,
                    query="SELECT user_id AS entity_id, variant, exposed_at AS timestamp FROM exposures",
                    unit={"unit_type": "customer", "id_namespace": "billing_customer_id"},
                )
            ),
        )

    def test_warehouse_native_exposures_come_from_the_warehouse(self):
        # An excluded variant stays out of the exposures, but its rows aren't unknown to the diagnostic.
        self.experiment.excluded_variants = ["holdout"]
        self.experiment.save()
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        with (
            patch(
                "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled",
                return_value=True,
            ),
            patch(
                "products.experiments.backend.hogql_queries.experiment_exposures_query_runner.execute_hogql_query"
            ) as warehouse,
        ):
            warehouse.side_effect = [
                HogQLQueryResponse(
                    columns=["day", "variant", "exposures"],
                    results=[
                        [date(2024, 1, 2), "control", 3],
                        [date(2024, 1, 2), "test", 2],
                        [date(2024, 1, 3), "control", 1],
                        [date(2024, 1, 3), MULTIPLE_VARIANT_KEY, 1],
                    ],
                ),
                # The second statement counts the rows the first one left out, by reason.
                HogQLQueryResponse(
                    columns=["reason", "value", "row_count", "reason_row_count"],
                    results=[["unknown_variant", "Control", 3, 7], ["empty_id", None, 1, 1]],
                ),
            ]
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=self._warehouse_native_query(str(connection.id))
            ).calculate()

        statement, left_out = (call.kwargs for call in warehouse.call_args_list)
        assert statement["send_raw_query"] is True
        assert statement["connection_id"] == str(connection.id)
        assert "FROM exposures" in statement["query"]
        assert "DATE(" in statement["query"] and "'UTC'" in statement["query"]
        assert left_out["connection_id"] == str(connection.id) and "unknown_variant" in left_out["query"]
        assert "'holdout'" in left_out["query"] and "'holdout'" not in statement["query"]
        # The statement names at most 50 values, so the total of the reason comes with them.
        assert response.rows_left_out == ExperimentWarehouseNativeRowsLeftOut(
            unknown_variants={"Control": 3}, unknown_variant_rows=7, empty_id=1
        )
        assert response.total_exposures == {"control": 4, "test": 2, MULTIPLE_VARIANT_KEY: 1}
        control = next(series for series in response.timeseries if series.variant == "control")
        assert control.exposure_counts == [0, 3, 4, 4, 4, 4, 4]
        assert response.exposed_by_library is None
        # The rows the run left out become a finding. The other exposure health checks read flag calls and exposure
        # events, which a warehouse has neither of.
        statuses = {check.key: check.status for check in response.health_checks}
        assert statuses.pop(ExperimentExposureHealthCheckKey.EXPOSURE_ROWS_LEFT_OUT) == (
            ExperimentExposureHealthCheckStatus.FINDING
        )
        assert set(statuses.values()) == {ExperimentExposureHealthCheckStatus.NOT_CHECKED}
        assert [(finding.code, finding.subcode) for finding in response.health_findings] == [
            (ExperimentExposureHealthFindingCode.EXPOSURE_ROWS_LEFT_OUT, "unknown_variant")
        ]

    def test_a_failing_diagnostic_keeps_the_exposures(self):
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        with (
            patch(
                "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled",
                return_value=True,
            ),
            patch(
                "products.experiments.backend.hogql_queries.experiment_exposures_query_runner.execute_hogql_query"
            ) as warehouse,
        ):
            warehouse.side_effect = [
                HogQLQueryResponse(columns=["day", "variant", "exposures"], results=[[date(2024, 1, 2), "control", 3]]),
                DirectQueryTimeoutError("BigQuery query timed out."),
            ]
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=self._warehouse_native_query(str(connection.id))
            ).calculate()

        assert response.total_exposures["control"] == 3
        assert response.rows_left_out is None
        left_out = next(
            check
            for check in response.health_checks
            if check.key == ExperimentExposureHealthCheckKey.EXPOSURE_ROWS_LEFT_OUT
        )
        assert (left_out.status, response.health_findings) == (ExperimentExposureHealthCheckStatus.NOT_CHECKED, [])

    def test_a_warehouse_error_names_the_customers_query(self):
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        query = self._warehouse_native_query(str(connection.id))
        assert query.exposure_criteria is not None
        assert isinstance(query.exposure_criteria.exposure_config, ExperimentWarehouseNativeExposureConfig)
        customer_query = query.exposure_criteria.exposure_config.query

        def fail_on_the_customers_line(**kwargs: Any) -> None:
            line = kwargs["query"].split("\n").index(customer_query) + 1
            raise DirectQueryTimeoutError(
                f"Unrecognized name: variant at [{line}:8]; reason: invalidQuery, location: query"
            )

        with (
            patch(
                "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled",
                return_value=True,
            ),
            patch(
                "products.experiments.backend.hogql_queries.experiment_exposures_query_runner.execute_hogql_query",
                side_effect=fail_on_the_customers_line,
            ),
        ):
            with self.assertRaises(DirectQueryTimeoutError) as raised:
                ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        assert str(raised.exception) == "Unrecognized name: variant at [1:8] of the exposure query"

    def test_publishing_and_shared_links_need_access_to_the_connection(self):
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        query = self._warehouse_native_query(str(connection.id))
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        AccessControl.objects.create(team=self.team, resource="external_data_source", access_level="none")

        with patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            # Publishing a link to the query asks the runner's access hook, and records only an access control error.
            self.assertEqual(
                denied_query_resources(self.user, self.team, [query.model_dump(mode="json")]),
                ["external_data_source"],
            )
            # A shared link reads without a user, and the cached totals would otherwise answer it.
            share = SharingConfiguration.objects.create(team=self.team, enabled=True)
            with self.assertRaises(DjangoPermissionDenied):
                ExperimentExposuresQueryRunner(team=self.team, query=query, user=SharedLinkUser(share))

    def test_a_warehouse_native_exposure_on_a_missing_connection_is_a_query_error(self):
        # The request carries its own criteria, so a connection that does not exist reaches the runner without
        # a save. It must fail as a query error (a 400), not as a server error.
        with (
            patch(
                "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled",
                return_value=True,
            ),
            self.assertRaises(ValidationError) as ctx,
        ):
            ExperimentExposuresQueryRunner(
                team=self.team, query=self._warehouse_native_query("00000000-0000-0000-0000-000000000000")
            ).calculate()

        assert "does not exist, or you do not have access" in str(ctx.exception)

    def test_missing_experiment_raises_validation_error(self):
        # Cached exposure queries can outlive their experiment; a stale id must
        # surface as a validation error, not an uncaught Experiment.DoesNotExist.
        query = self._null_multivariate_query()
        query.experiment_id = self.experiment.id + 1000

        with self.assertRaises(ValidationError) as ctx:
            ExperimentExposuresQueryRunner(team=self.team, query=query)

        self.assertIn("not found", str(ctx.exception))

    @parameterized.expand(
        [
            ("window_in_range", "UTC", "2024-01-01T00:00:00+00:00", "2024-01-10T00:00:00+00:00", None),
            ("end_tomorrow", "UTC", "2024-01-01T00:00:00+00:00", "2024-01-16T00:00:00+00:00", None),
            (
                "end_just_past_tomorrow",
                "UTC",
                "2024-01-01T00:00:00+00:00",
                "2024-01-16T12:00:01+00:00",
                "in the future",
            ),
            ("start_before_2015", "UTC", "2014-12-31T00:00:00+00:00", "2024-01-10T00:00:00+00:00", "before 2015"),
            ("start_in_year_one_west_of_utc", "America/New_York", "0001-01-01T00:00:00+00:00", None, "before 2015"),
            (
                "end_in_year_9999_east_of_utc",
                "Asia/Tokyo",
                "2024-01-01T00:00:00+00:00",
                "9999-12-31T23:00:00+00:00",
                "in the future",
            ),
            ("naive_start_in_year_one", "UTC", "0001-01-01T00:00:00", "2024-01-10T00:00:00", "before 2015"),
            ("start_in_year_9999_east_of_utc", "Asia/Tokyo", "9999-12-31T23:00:00+00:00", None, "in the future"),
            (
                "end_in_year_one_west_of_utc",
                "America/New_York",
                "2020-01-01T00:00:00+00:00",
                "0001-01-01T00:00:00+00:00",
                "before 2015",
            ),
            ("twenty_variants_since_2015", "UTC", "2015-01-01T00:00:00+00:00", None, None, 20),
            ("hundred_variants_since_2015", "UTC", "2015-01-01T00:00:00+00:00", None, "too many variants", 100),
            (
                "end_before_start",
                "UTC",
                "2024-01-01T12:00:00+00:00",
                "2024-01-01T00:00:00+00:00",
                "before its start date",
            ),
            (
                "many_variants_across_mixed_offsets",
                "UTC",
                "2024-01-03T00:00:00+14:00",
                "2024-01-01T23:00:00-12:00",
                "too many variants",
                130_000,
            ),
            (
                "many_variants_within_one_day",
                "UTC",
                "2024-01-01T00:00:00+00:00",
                "2024-01-01T12:00:00+00:00",
                "too many variants",
                130_000,
            ),
        ]
    )
    @time_machine.travel("2024-01-15T12:00:00Z", tick=False)
    def test_out_of_range_window_is_a_validation_error(
        self,
        _name: str,
        timezone: str,
        start_date: str,
        end_date: str | None,
        error: str | None,
        variant_count: int | None = None,
    ) -> None:
        self.team.timezone = timezone
        self.team.save()
        feature_flag = model_to_dict(self.feature_flag)
        if variant_count is not None:
            feature_flag["filters"]["multivariate"]["variants"] = [
                {"key": f"variant-{i}", "rollout_percentage": 0} for i in range(variant_count)
            ]
        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=feature_flag,
            start_date=start_date,
            end_date=end_date,
            exposure_criteria=None,
        )

        if error is None:
            ExperimentExposuresQueryRunner(team=self.team, query=query)
        else:
            with self.assertRaisesMessage(ValidationError, error):
                ExperimentExposuresQueryRunner(team=self.team, query=query)

    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_exposure_query_resolves_soft_deleted_feature_flag_key(self):
        # Exposure events are captured under the flag's original key.
        original_key = self.feature_flag.key
        ff_property = f"$feature/{original_key}"
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": original_key,
                        },
                    },
                ],
                "user_control_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": original_key,
                        },
                    },
                ],
                "user_test_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": original_key,
                        },
                    },
                ],
            },
            self.team,
        )
        flush_persons_and_events()

        # Soft-deleting a flag linked to a stopped experiment renames its key to free it up.
        # The exposure query must resolve back to the original key to find the captured events.
        self.feature_flag.key = f"{original_key}:deleted:{self.feature_flag.id}"
        self.feature_flag.deleted = True
        self.feature_flag.save(update_fields=["key", "deleted"])

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        response = ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual(response.total_exposures, {"control": 2, "test": 1})

    @parameterized.expand(
        [
            # (name, cutoff set, experiment start/end offsets, query start offset, expected exposures)
            ("fully_before_cutoff", True, -14, -7, -14, {"control": 3, "test": 3}),
            ("start_before_end_after_cutoff", True, -7, 7, -7, {"control": 3, "test": 3}),
            ("fully_after_cutoff", True, 7, 14, 7, {"control": 1, "test": 2}),
            ("fully_after_cutoff_without_cutoff_set", False, 7, 14, 7, {"control": 3, "test": 3}),
            ("query_window_starts_after_cutoff", True, -7, 14, 7, {"control": 3, "test": 3}),
        ]
    )
    @time_machine.travel(EXPERIMENT_EXPOSURE_EVENT_CUTOFF + timedelta(days=30), tick=False)
    def test_exposure_event_selected_relative_to_cutoff(
        self,
        _name,
        cutoff_set,
        start_offset_days,
        end_offset_days,
        query_start_offset_days,
        expected_exposures,
    ):
        cutoff = EXPERIMENT_EXPOSURE_EVENT_CUTOFF.replace(tzinfo=None)
        start_date = cutoff + timedelta(days=start_offset_days)
        end_date = cutoff + timedelta(days=end_offset_days)
        query_start_date = cutoff + timedelta(days=query_start_offset_days)
        experiment = self.create_experiment(
            name="cutoff-experiment",
            feature_flag=self.feature_flag,
            start_date=start_date,
            end_date=end_date,
        )

        ff_property = f"$feature/{self.feature_flag.key}"

        def exposure(event: str, variant: str, timestamp: datetime) -> dict:
            return {
                "event": event,
                "timestamp": timestamp.isoformat(),
                "properties": {
                    "$feature_flag_response": variant,
                    ff_property: variant,
                    "$feature_flag": self.feature_flag.key,
                },
            }

        legacy_ts = query_start_date + timedelta(days=1)
        new_ts = end_date - timedelta(days=1)
        # Both events are seeded inside every experiment window, with disjoint user sets and
        # asymmetric counts, so total_exposures reveals which event the query counted:
        # $feature_flag_called yields control=2/test=1, $experiment_exposure yields
        # control=1/test=2, and counting both yields control=3/test=3. The users with only
        # $experiment_exposure stand for exposures after ingestion stops writing
        # $feature_flag_called, which an experiment on $feature_flag_called must still count.
        journeys_for(
            {
                "user_legacy_control_1": [exposure("$feature_flag_called", "control", legacy_ts)],
                "user_legacy_control_2": [exposure("$feature_flag_called", "control", legacy_ts)],
                "user_legacy_test_1": [exposure("$feature_flag_called", "test", legacy_ts)],
                "user_new_control_1": [exposure(EXPERIMENT_EXPOSURE_EVENT, "control", new_ts)],
                "user_new_test_1": [exposure(EXPERIMENT_EXPOSURE_EVENT, "test", new_ts)],
                "user_new_test_2": [exposure(EXPERIMENT_EXPOSURE_EVENT, "test", new_ts)],
            },
            self.team,
        )
        flush_persons_and_events()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=None,
            start_date=query_start_date.isoformat(),
            end_date=experiment.end_date.isoformat(),
            exposure_criteria=experiment.exposure_criteria,
        )

        with override_exposure_event_cutoff(enabled=cutoff_set):
            response = ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual(response.total_exposures, expected_exposures)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_returns_correct_timeseries(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        # Create test data using journeys
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_5": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )

        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 2)  # Two variants with data

        control_series = next(series for series in response.timeseries if series.variant == "control")
        test_series = next(series for series in response.timeseries if series.variant == "test")

        # Daily cumulative exposures for control variant:
        # Day 0 (Jan 1): 0 exposures
        # Day 1 (Jan 2): 2 new users exposed
        # Day 2 (Jan 3): 2 more users exposed, total 4
        # Days 3-6: No new exposures, remains at 4
        self.assertEqual(control_series.exposure_counts, [0, 2, 4, 4, 4, 4, 4])
        self.assertEqual(len(control_series.days), 7)

        # Daily cumulative exposures for test variant:
        # Day 0 (Jan 1): 0 exposures
        # Day 1 (Jan 2): 3 new users exposed
        # Day 2 (Jan 3): 2 more users exposed, total 5
        # Days 3-6: No new exposures, remains at 5
        self.assertEqual(test_series.exposure_counts, [0, 3, 5, 5, 5, 5, 5])
        self.assertEqual(len(test_series.days), 7)

        self.assertEqual(response.total_exposures["control"], 4)
        self.assertEqual(response.total_exposures["test"], 5)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_counts_users_only_on_first_exposure(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        journeys_for(
            {
                "user_control_1": [
                    # First exposure on Jan 2
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    # Second exposure on Jan 3 - should not be counted
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_1": [
                    # First exposure on Jan 2
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    # Later exposures on Jan 3 and 4 - should not be counted
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-04",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_2": [
                    # Only exposure on Jan 3
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )

        response = query_runner.calculate()

        control_series = next(series for series in response.timeseries if series.variant == "control")
        test_series = next(series for series in response.timeseries if series.variant == "test")

        # Daily cumulative exposures for control variant:
        # Day 0 (Jan 1): 0 exposures
        # Day 1 (Jan 2): 1 new user exposed
        # Days 2-6: No new exposures (second exposure of user_control_1 not counted)
        self.assertEqual(control_series.exposure_counts, [0, 1, 1, 1, 1, 1, 1])

        # Daily cumulative exposures for test variant:
        # Day 0 (Jan 1): 0 exposures
        # Day 1 (Jan 2): 1 new user exposed
        # Day 2 (Jan 3): 1 more user exposed (user_test_2), total 2
        # Days 3-6: No new exposures (additional exposures of user_test_1 not counted)
        self.assertEqual(test_series.exposure_counts, [0, 1, 2, 2, 2, 2, 2])

        self.assertEqual(response.total_exposures["control"], 1)
        self.assertEqual(response.total_exposures["test"], 2)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_filters_test_accounts(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        _create_person(
            distinct_ids=["user_internal_1"],
            properties={
                "email": "test@posthog.com",
            },
            team=self.team,
        )

        # Extraneous event that's filtered by the internal filter
        _create_event(
            distinct_id="user_internal_1",
            event="$feature_flag_called",
            timestamp="2024-01-05",
            properties={
                "$feature_flag_response": "test",
                ff_property: "test",
                "$feature_flag": self.feature_flag.key,
            },
            team=self.team,
        )

        # Create test data using journeys
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_5": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        self.experiment.exposure_criteria = {"filterTestAccounts": True}
        if use_precomputation:
            self._enable_precomputation()
        self.experiment.save()

        self.team.test_account_filters = [
            {
                "key": "email",
                "value": "@posthog.com",
                "operator": "not_icontains",
                "type": "person",
            }
        ]
        self.team.save()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 2)

        self.assertEqual(response.total_exposures["control"], 4)
        self.assertEqual(response.total_exposures["test"], 5)

        # Run again with filterTestAccounts set to False
        self.experiment.exposure_criteria = {"filterTestAccounts": False}
        if use_precomputation:
            self._clean_preaggregation_data()
            self._enable_precomputation()
        self.experiment.save()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 2)
        self.assertEqual(response.total_exposures["control"], 4)
        self.assertEqual(response.total_exposures["test"], 6)

    @parameterized.expand(
        [
            ("pageview_direct", "$pageview", False),
            ("pageview_precomputed", "$pageview", True),
            ("feature_flag_called_direct", "$feature_flag_called", False),
            ("feature_flag_called_precomputed", "$feature_flag_called", True),
        ]
    )
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_with_custom_exposure(self, _name, exposure_event, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        if exposure_event == "$feature_flag_called":
            ff_property = f"$feature_flag_response"
            add_feature_flag_property = True
        else:
            ff_property = f"$feature/{self.feature_flag.key}"
            add_feature_flag_property = False

        def _generate_properties(variant: str):
            properties = {ff_property: variant}
            if add_feature_flag_property:
                properties["$feature_flag"] = self.feature_flag.key
            return properties

        # Create test data using journeys
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-02",
                        "properties": _generate_properties("control"),
                    },
                ],
                "user_control_2": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-02",
                        "properties": _generate_properties("control"),
                    },
                ],
                "user_control_3": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-03",
                        "properties": _generate_properties("control"),
                    },
                ],
                "user_control_4": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-03",
                        "properties": _generate_properties("control"),
                    },
                ],
                "user_test_1": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-02",
                        "properties": _generate_properties("test"),
                    },
                ],
                "user_test_2": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-02",
                        "properties": _generate_properties("test"),
                    },
                ],
                "user_test_3": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-02",
                        "properties": _generate_properties("test"),
                    },
                ],
                "user_test_4": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-03",
                        "properties": _generate_properties("test"),
                    },
                ],
                "user_test_5": [
                    {
                        "event": exposure_event,
                        "timestamp": "2024-01-03",
                        "properties": _generate_properties("test"),
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        exposure_config = ExperimentEventExposureConfig(
            event=exposure_event,
            properties=[
                {"key": "plan", "operator": "is_not", "value": "free", "type": "event"},
            ],
        )
        self.experiment.exposure_criteria = {
            "exposure_config": exposure_config.model_dump(mode="json"),
        }
        if use_precomputation:
            self._enable_precomputation()
        self.experiment.save()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 2)

        self.assertEqual(response.total_exposures["control"], 4)
        self.assertEqual(response.total_exposures["test"], 5)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_without_feature_flag_property(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        # Create test data using journeys
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "",  # Intentionally empty, should still be included as some SDKs don't include this
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_3": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_4": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_5": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 2)

        self.assertEqual(response.total_exposures["control"], 4)
        self.assertEqual(response.total_exposures["test"], 5)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_with_multiple_variant_exposures(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_control_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_1": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                # user_test_2 is exposed to both variants and should be put in the multiple variant group
                "user_test_2": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(len(response.timeseries), 3)

        self.assertEqual(response.total_exposures["control"], 2)
        self.assertEqual(response.total_exposures["test"], 1)
        self.assertEqual(response.total_exposures[MULTIPLE_VARIANT_KEY], 1)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_using_group_aggregation(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        self.experiment.start_date = datetime(2024, 1, 1).replace(tzinfo=ZoneInfo("UTC"))
        self.experiment.end_date = datetime(2024, 1, 8).replace(tzinfo=ZoneInfo("UTC"))
        if use_precomputation:
            self._enable_precomputation()
        self.experiment.save()

        group_type_index = 0
        self.feature_flag.filters["aggregation_group_type_index"] = group_type_index
        self.feature_flag.save()

        create_standard_group_test_events(self.team, self.feature_flag)

        flush_persons_and_events()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        self.assertEqual(response.total_exposures["control"], 2)
        self.assertEqual(response.total_exposures["test"], 3)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_multiple_variant_handling_first_seen(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        # Set the experiment to use first_seen handling for multiple variants
        self.experiment.exposure_criteria = {"multiple_variant_handling": "first_seen"}
        if use_precomputation:
            self._enable_precomputation()
        self.experiment.save()

        journeys_for(
            {
                "user_control_only": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                "user_test_only": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                # User who sees control first, then test (should be counted as control)
                "user_multiple_control_first": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-03",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
                # User who sees test first, then control (should be counted as test)
                "user_multiple_test_first": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": "test",
                            ff_property: "test",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-04",
                        "properties": {
                            "$feature_flag_response": "control",
                            ff_property: "control",
                            "$feature_flag": self.feature_flag.key,
                        },
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )
        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )
        response = query_runner.calculate()

        # With first_seen handling:
        # - user_control_only: counted in control
        # - user_test_only: counted in test
        # - user_multiple_control_first: counted in control (first seen variant)
        # - user_multiple_test_first: counted in test (first seen variant)
        self.assertEqual(response.total_exposures["control"], 2)  # user_control_only + user_multiple_control_first
        self.assertEqual(response.total_exposures["test"], 2)  # user_test_only + user_multiple_test_first

        # Verify no MULTIPLE_VARIANT_KEY appears in total_exposures for first_seen handling
        self.assertNotIn(MULTIPLE_VARIANT_KEY, response.total_exposures)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_exposure_query_with_action_as_exposure_criteria(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        # Create an action for purchase events with specific properties
        action = create_action(
            name="Qualified Purchase",
            team=self.team,
            steps_json=[{"event": "purchase", "properties": [{"key": "plan", "value": "premium", "type": "event"}]}],
        )

        ff_property = f"$feature/{self.feature_flag.key}"

        # Create test data - only premium purchases should count as exposures
        journeys_for(
            {
                "user_control_1": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-02",
                        "properties": {ff_property: "control", "plan": "premium"},
                    },
                ],
                "user_control_2": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-02",
                        "properties": {ff_property: "control", "plan": "premium"},
                    },
                ],
                "user_control_3": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-03",
                        "properties": {ff_property: "control", "plan": "basic"},  # Should NOT count
                    },
                ],
                "user_test_1": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-02",
                        "properties": {ff_property: "test", "plan": "premium"},
                    },
                ],
                "user_test_2": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-02",
                        "properties": {ff_property: "test", "plan": "premium"},
                    },
                ],
                "user_test_3": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-02",
                        "properties": {ff_property: "test", "plan": "premium"},
                    },
                ],
                "user_test_4": [
                    {
                        "event": "purchase",
                        "timestamp": "2024-01-03",
                        "properties": {ff_property: "test", "plan": "basic"},  # Should NOT count
                    },
                ],
            },
            self.team,
        )

        flush_persons_and_events()

        # Set exposure criteria to use the action
        self.experiment.exposure_criteria = {"exposure_config": ActionsNode(id=action.id).model_dump(mode="json")}
        if use_precomputation:
            self._enable_precomputation()
        self.experiment.save()

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat(),
            exposure_criteria=self.experiment.exposure_criteria,
        )

        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )

        response = query_runner.calculate()

        # Only premium purchases should be counted as exposures
        # Control: user_control_1 and user_control_2 (user_control_3 has basic plan)
        # Test: user_test_1, user_test_2, user_test_3 (user_test_4 has basic plan)
        self.assertEqual(response.total_exposures["control"], 2)
        self.assertEqual(response.total_exposures["test"], 3)

        # Verify timeseries data
        control_series = next((s for s in response.timeseries if s.variant == "control"), None)
        test_series = next((s for s in response.timeseries if s.variant == "test"), None)

        assert control_series is not None
        assert test_series is not None

        # All control exposures on 2024-01-02
        self.assertEqual(control_series.exposure_counts[-1], 2)
        # All test exposures on 2024-01-02
        self.assertEqual(test_series.exposure_counts[-1], 3)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_calculation_with_balanced_distribution(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        # Create balanced exposures (50 control, 50 test for 50/50 split)
        journeys = {}
        for i in range(50):
            journeys[f"user_control_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "control",
                        ff_property: "control",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]
            journeys[f"user_test_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "test",
                        ff_property: "test",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]

        journeys_for(journeys, self.team)
        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )

        response = query_runner.calculate()

        self.assertIsNotNone(response.sample_ratio_mismatch)

        # With perfectly balanced distribution, p-value should be 1.0
        self.assertEqual(response.sample_ratio_mismatch.p_value, 1.0)

        # Expected counts should match observed for 50/50 split
        self.assertEqual(response.sample_ratio_mismatch.expected["control"], 50.0)
        self.assertEqual(response.sample_ratio_mismatch.expected["test"], 50.0)

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_calculation_detects_significant_mismatch(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        # Create highly imbalanced exposures (90 control, 10 test for 50/50 split)
        # This should trigger SRM detection
        journeys = {}
        for i in range(90):
            journeys[f"user_control_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "control",
                        ff_property: "control",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]

        for i in range(10):
            journeys[f"user_test_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "test",
                        ff_property: "test",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]

        journeys_for(journeys, self.team)
        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=model_to_dict(self.experiment.holdout) if self.experiment.holdout else None,
            start_date=self.experiment.start_date.isoformat() if self.experiment.start_date else None,
            end_date=self.experiment.end_date.isoformat() if self.experiment.end_date else None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        query_runner = ExperimentExposuresQueryRunner(
            team=self.team,
            query=query,
        )

        response = query_runner.calculate()

        self.assertIsNotNone(response.sample_ratio_mismatch)

        # With 90/10 split on a 50/50 expected, p-value should be very low
        # (well below the 0.001 threshold for SRM detection)
        self.assertLess(response.sample_ratio_mismatch.p_value, 0.001)
        self.assertEqual(
            [(finding.code, finding.check) for finding in response.health_findings or []],
            [(ExperimentExposureHealthFindingCode.SRM, ExperimentExposureHealthCheckKey.SRM)],
        )
        srm_check = next(check for check in response.health_checks or [] if check.key == "srm")
        self.assertEqual(
            (srm_check.values, srm_check.rule and srm_check.rule.model_dump(mode="json"), srm_check.as_of),
            (
                {"p_value": response.sample_ratio_mismatch.p_value, "compared_count": 100, "multiple_variant_count": 0},
                {
                    "value": "p_value",
                    "threshold": 0.001,
                    "warns": "below",
                    "test": "chi_squared",
                    "minimum": {"value": "compared_count", "threshold": 100},
                },
                datetime(2024, 1, 7, tzinfo=UTC),
            ),
        )

        # Expected counts should be 50/50 of total (100)
        self.assertEqual(response.sample_ratio_mismatch.expected["control"], 50.0)
        self.assertEqual(response.sample_ratio_mismatch.expected["test"], 50.0)

    @parameterized.expand(
        [
            ("direct", False, None, datetime(2024, 1, 7, 12, 20, tzinfo=UTC)),
            ("precomputed", True, None, datetime(2024, 1, 7, 12, tzinfo=UTC)),
            (
                "direct_with_a_future_end_date",
                False,
                "2024-01-07T20:00:00+00:00",
                datetime(2024, 1, 7, 12, 20, tzinfo=UTC),
            ),
        ]
    )
    def test_as_of_is_the_end_of_the_exposures_that_the_answer_counts(
        self, _name: str, use_precomputation: bool, end_date: str | None, as_of: datetime
    ) -> None:
        self._setup_precomputation_test(use_precomputation)
        for day, variant in [("2024-01-02", "control"), ("2024-01-07", "test")]:
            _create_event(
                distinct_id=f"{day}_{variant}",
                event="$feature_flag_called",
                timestamp=f"{day}T09:00:00Z",
                properties={
                    "$feature_flag_response": variant,
                    f"$feature/{self.feature_flag.key}": variant,
                    "$feature_flag": self.feature_flag.key,
                },
                team=self.team,
            )
        flush_persons_and_events()

        with time_machine.travel("2024-01-07T12:00:00Z", tick=False):
            self._save_experiment_with_precomputation(self.experiment, use_precomputation)
            query = self._running_exposure_query().model_copy(update={"end_date": end_date})
            ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()
        # Inside the TTL of today's precomputed window, so this read serves the build of the first read.
        with time_machine.travel("2024-01-07T12:20:00Z", tick=False):
            response = ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual({check.as_of for check in response.health_checks or [] if check.key == "srm"}, {as_of})

    def _expose_users_behind_a_test_account_filter(
        self,
        users: int,
        test_accounts: int,
        test_account_filter: dict[str, Any],
        event_properties: dict[str, Any] | None = None,
    ) -> None:
        self.feature_flag.last_called_at = datetime(2024, 1, 1, 12, tzinfo=UTC)
        self.feature_flag.save()
        self.team.test_account_filters = [test_account_filter]
        self.team.save()
        self.experiment.exposure_criteria = {"filterTestAccounts": True}
        for i in range(users + test_accounts):
            domain = "example.com" if i >= users else "example.org"
            _create_person(distinct_ids=[f"person_{i}"], properties={"email": f"person{i}@{domain}"}, team=self.team)
            _create_event(
                distinct_id=f"person_{i}",
                event="$feature_flag_called",
                timestamp="2024-01-01T10:00:00Z",
                properties={
                    "$feature_flag_response": "test",
                    "$feature_flag": self.feature_flag.key,
                    **(event_properties or {}),
                },
                team=self.team,
            )
        flush_persons_and_events()

    def _running_exposure_query(self) -> ExperimentExposureQuery:
        self.experiment.end_date = None
        self.experiment.save()
        return ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            start_date=self.experiment.start_date.isoformat(),
            end_date=None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

    @parameterized.expand(
        [
            ("reader_of_the_flag", True, None, "split_changed"),
            ("userless_run", False, None, None),
            ("reader_after_the_end", True, datetime(2024, 1, 6, 12, tzinfo=UTC), "split_changed"),
            ("exposure_action", True, None, "split_changed", True),
        ]
    )
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_names_a_split_change_for_a_reader_of_the_flag_history(
        self, _name: str, as_user: bool, end_date: datetime | None, subcode: str | None, exposure_action: bool = False
    ) -> None:
        ff_property = f"$feature/{self.feature_flag.key}"
        # 90/10 before the change on 2024-01-03, and the current 50/50 split after it.
        journeys_for(
            {
                f"user_{day}_{variant}_{i}": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": day,
                        "properties": {
                            "$feature_flag_response": variant,
                            ff_property: variant,
                            "$feature_flag": self.feature_flag.key,
                        },
                    }
                ]
                for day, counts in (
                    ("2024-01-02", (("control", 90), ("test", 10))),
                    ("2024-01-04", (("control", 60), ("test", 60))),
                )
                for variant, count in counts
                for i in range(count)
            },
            self.team,
        )
        flush_persons_and_events()
        self._log_split_change_from_90_10_on_2024_01_03()
        if exposure_action:
            action = create_action(name="Flag call", team=self.team, steps_json=[{"event": "$feature_flag_called"}])
            self.experiment.exposure_criteria = {"exposure_config": ActionsNode(id=action.id).model_dump(mode="json")}
        query = self._running_exposure_query()
        if end_date is not None:
            self.experiment.end_date = end_date
            self.experiment.save()
            query = query.model_copy(update={"end_date": end_date.isoformat()})

        response = ExperimentExposuresQueryRunner(
            team=self.team, query=query, user=self.user if as_user else None
        ).calculate()

        self.assertEqual(
            [(finding.code, finding.subcode, finding.actions) for finding in response.health_findings or []],
            [
                (
                    ExperimentExposureHealthFindingCode.SRM,
                    subcode,
                    [ExperimentExposureHealthFindingActionKind.MOVE_START_DATE] if exposure_action else [],
                )
            ],
        )

    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_segments_after_a_split_change_count_only_the_users_first_exposed_after_it(self) -> None:
        ff_property = f"$feature/{self.feature_flag.key}"
        # Web 1.0.0 got the old 90/10 split before the change. After it, web 2.0.0 matches the current 50/50 split
        # and posthog-node 4.2.1 doesn't.
        journeys_for(
            {
                f"user_{library}_{version}_{variant}_{i}": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": day,
                        "properties": {
                            "$feature_flag_response": variant,
                            ff_property: variant,
                            "$feature_flag": self.feature_flag.key,
                            "$lib": library,
                            "$lib_version": version,
                        },
                    }
                ]
                for day, library, version, counts in (
                    ("2024-01-02", "web", "1.0.0", (("control", 200), ("test", 10))),
                    ("2024-01-04", "web", "2.0.0", (("control", 60), ("test", 60))),
                    ("2024-01-04", "posthog-node", "4.2.1", (("control", 15), ("test", 105))),
                )
                for variant, count in counts
                for i in range(count)
            },
            self.team,
        )
        flush_persons_and_events()
        self._log_split_change_from_90_10_on_2024_01_03()

        response = ExperimentExposuresQueryRunner(
            team=self.team, query=self._running_exposure_query(), user=self.user
        ).calculate()

        [finding] = response.health_findings or []
        versions = sorted(
            str(value) for key, value in finding.evidence.items() if re.fullmatch(r"library_version_\d+", key)
        )
        self.assertEqual((finding.subcode, versions), ("split_changed", ["2.0.0", "4.2.1"]))
        self.assertIn(
            'The mismatch comes from users whose first exposure was sent by version "4.2.1" of the "posthog-node" '
            "library.",
            finding.detail,
        )

    def _log_split_change_from_90_10_on_2024_01_03(self) -> None:
        before = {
            **self.feature_flag.filters,
            "multivariate": {
                "variants": [{"key": "control", "rollout_percentage": 90}, {"key": "test", "rollout_percentage": 10}]
            },
        }
        ActivityLog.objects.create(
            team_id=self.team.id,
            scope="FeatureFlag",
            item_id=str(self.feature_flag.id),
            activity="updated",
            detail={
                "changes": [
                    {
                        "type": "FeatureFlag",
                        "action": "changed",
                        "field": "filters",
                        "before": before,
                        "after": self.feature_flag.filters,
                    }
                ]
            },
            created_at=datetime(2024, 1, 3, tzinfo=UTC),
        )

    @parameterized.expand([("signed_in_reader", True), ("userless_run", False)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_splits_the_exposures_by_the_library_and_page_of_the_first_exposure(
        self, _name: str, as_user: bool
    ) -> None:
        def exposure(variant: str, timestamp: str, library: str, version: str, **place: str | None) -> dict[str, Any]:
            return {
                "event": "$feature_flag_called",
                "timestamp": timestamp,
                "properties": {
                    "$feature_flag_response": variant,
                    "$feature_flag": self.feature_flag.key,
                    "$lib": library,
                    "$lib_version": version,
                    **{key: value for key, value in place.items() if value},
                },
            }

        # Seven pages, so that the two smallest share the "other" segment, and one of them has a path per document
        # that the team's path cleaning groups. Half of the users first exposed on the web are exposed by the server
        # later, and stay web users.
        self.team.path_cleaning_filters = [{"alias": "/docs/:page", "regex": "/docs/\\d+"}]
        self.team.save()
        pages = [
            page
            for page, users in (
                ("/", 34),
                ("/pricing", 20),
                ("/docs/{i}", 15),
                ("/blog", 12),
                ("/about", 10),
                ("/careers", 5),
                ("/contact", 4),
            )
            for i in range(users)
            for page in (page.format(i=i),)
        ]
        web_first = {
            f"web_{variant}_{i}": [
                exposure(variant, "2024-01-02T10:00:00Z", "web", "1.200.0", **{"$pathname": page}),
                *([exposure(variant, "2024-01-03T10:00:00Z", "posthog-node", "4.2.1")] if i % 2 else []),
            ]
            for variant in ("control", "test")
            for i, page in enumerate(pages)
        }
        server_only = {
            f"server_{variant}_{i}": [exposure(variant, "2024-01-03T10:00:00Z", "posthog-node", "4.2.1")]
            for variant, count in (("control", 5), ("test", 120))
            for i in range(count)
        }
        mobile = {
            f"mobile_{variant}_{i}": [
                exposure(variant, "2024-01-02T11:00:00Z", "posthog-ios", "3.0.0", **{"$screen_name": "Checkout"})
            ]
            for variant in ("control", "test")
            for i in range(10)
        }
        journeys_for({**web_first, **server_only, **mobile}, self.team)
        flush_persons_and_events()

        response = ExperimentExposuresQueryRunner(
            team=self.team, query=self._running_exposure_query(), user=self.user if as_user else None
        ).calculate()

        [finding] = response.health_findings or []
        self.assertEqual(
            (finding.code, finding.subcode, finding.reason),
            (ExperimentExposureHealthFindingCode.SRM, None, "library_version"),
        )
        self.assertIn(
            'The mismatch comes from users whose first exposure was sent by version "4.2.1" of the "posthog-node" '
            "library.",
            finding.detail,
        )
        self.assertEqual(
            {key: value for key, value in finding.evidence.items() if not key.endswith("p_value")},
            {
                "share_off_split": 0.1667,
                "mismatch_started_on": "2024-01-03",
                "located_dimensions": "library,library_version",
                "library_1": "web",
                "library_1_exposed_control": 100,
                "library_1_exposed_test": 100,
                "library_2": "posthog-node",
                "library_2_exposed_control": 5,
                "library_2_exposed_test": 120,
                "library_3": "posthog-ios",
                "library_3_exposed_control": 10,
                "library_3_exposed_test": 10,
                "library_version_1": "1.200.0",
                "library_version_1_library": "web",
                "library_version_1_exposed_control": 100,
                "library_version_1_exposed_test": 100,
                "library_version_2": "4.2.1",
                "library_version_2_library": "posthog-node",
                "library_version_2_exposed_control": 5,
                "library_version_2_exposed_test": 120,
                "library_version_3": "3.0.0",
                "library_version_3_library": "posthog-ios",
                "library_version_3_exposed_control": 10,
                "library_version_3_exposed_test": 10,
                "page_1": "/",
                "page_1_exposed_control": 34,
                "page_1_exposed_test": 34,
                "page_2": "/pricing",
                "page_2_exposed_control": 20,
                "page_2_exposed_test": 20,
                "page_3": "/docs/:page",
                "page_3_exposed_control": 15,
                "page_3_exposed_test": 15,
                "page_4": "/blog",
                "page_4_exposed_control": 12,
                "page_4_exposed_test": 12,
                "page_5": "/about",
                "page_5_exposed_control": 10,
                "page_5_exposed_test": 10,
                "page_6": BREAKDOWN_OTHER_STRING_LABEL,
                "page_6_exposed_control": 9,
                "page_6_exposed_test": 9,
                "screen_1": "Checkout",
                "screen_1_exposed_control": 10,
                "screen_1_exposed_test": 10,
            },
        )

    @parameterized.expand(
        [
            ("persons_with_multiple_variants_excluded", False, "exclude", False),
            ("persons_by_first_seen_variant", False, "first_seen", False),
            ("persons_from_precomputed_exposures", False, "exclude", True),
            ("groups", True, "exclude", False),
        ]
    )
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_library_counts_add_up_to_the_total_exposures(
        self, _name: str, by_group: bool, multiple_variant_handling: str, use_precomputation: bool
    ) -> None:
        self._setup_precomputation_test(use_precomputation)
        if by_group:
            # HogQL blanks the group key of events from before the group type existed.
            create_group_type_mapping(
                team=self.team,
                project_id=self.team.project_id,
                group_type_index=0,
                group_type="organization",
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
            )
            self.feature_flag.filters["aggregation_group_type_index"] = 0
            self.feature_flag.save()
        self.experiment.exposure_criteria = {"multiple_variant_handling": multiple_variant_handling}
        self._save_experiment_with_precomputation(self.experiment, use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"
        libraries = ["web", "posthog-node", "posthog-python", "posthog-ios", "posthog-android", "custom-sdk", None]

        def exposure(unit: int, variant: str, timestamp: str, library: str | None) -> dict[str, Any]:
            return {
                # An experiment on $feature_flag_called also counts $experiment_exposure, which carries the `$lib` of
                # the SDK that sent it.
                "event": "$experiment_exposure" if unit % 5 == 0 else "$feature_flag_called",
                "timestamp": timestamp,
                "properties": {
                    "$feature_flag_response": variant,
                    ff_property: variant,
                    "$feature_flag": self.feature_flag.key,
                    "$group_0": f"org:{unit}",
                    **({"$lib": library} if library else {}),
                },
            }

        # Units from 100 see both variants. Every third unit is exposed again by another library, which must not
        # move it out of the library of its first exposure.
        journeys_for(
            {
                f"unit_{unit}": [
                    exposure(unit, "test" if 70 <= unit < 100 else "control", "2024-01-02T10:00:00Z", library),
                    *(
                        [exposure(unit, "test" if unit >= 70 else "control", "2024-01-03T10:00:00Z", "posthog-ruby")]
                        if unit >= 100 or unit % 3 == 0
                        else []
                    ),
                ]
                for unit in range(105)
                for library in [libraries[unit % len(libraries)]]
            },
            self.team,
        )
        flush_persons_and_events()

        response = ExperimentExposuresQueryRunner(
            team=self.team, query=self._running_exposure_query(), user=self.user
        ).calculate()

        [finding] = [
            finding
            for finding in response.health_findings or []
            if finding.code == ExperimentExposureHealthFindingCode.SRM
        ]
        segments: set[str] = set()
        exposed_by_variant: dict[str, float] = {}
        for key, value in finding.evidence.items():
            if re.fullmatch(r"library_\d+", key) and isinstance(value, str):
                segments.add(value)
            elif (match := re.fullmatch(r"library_\d+_exposed_(.+)", key)) and isinstance(value, int | float):
                exposed_by_variant[match.group(1)] = exposed_by_variant.get(match.group(1), 0) + value
        self.assertEqual(
            (
                exposed_by_variant,
                BREAKDOWN_OTHER_STRING_LABEL in segments,
                response.exposed_by_library,
            ),
            (
                response.total_exposures,
                True,
                # The precomputed exposures carry no library. A library outside PostHog's own SDKs counts as other.
                None
                if use_precomputation
                else {
                    "web": 15,
                    "posthog-node": 15,
                    "posthog-python": 15,
                    "posthog-ios": 15,
                    "posthog-android": 15,
                    BREAKDOWN_OTHER_STRING_LABEL: 15,
                    BREAKDOWN_NULL_STRING_LABEL: 15,
                },
            ),
        )

    @parameterized.expand([("timeout", ClickHouseQueryTimeOut(), True), ("other_error", RuntimeError("boom"), False)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_keeps_the_finding_when_the_segment_query_fails(
        self, _name: str, error: Exception, logged: bool
    ) -> None:
        ff_property = f"$feature/{self.feature_flag.key}"
        journeys_for(
            {
                f"user_{variant}_{i}": [
                    {
                        "event": "$feature_flag_called",
                        "timestamp": "2024-01-02",
                        "properties": {
                            "$feature_flag_response": variant,
                            ff_property: variant,
                            "$feature_flag": self.feature_flag.key,
                        },
                    }
                ]
                for variant, count in (("control", 90), ("test", 10))
                for i in range(count)
            },
            self.team,
        )
        flush_persons_and_events()

        query_types: list[str] = []

        def execute(**kwargs: Any) -> Any:
            query_types.append(kwargs["query_type"])
            if kwargs["query_type"] == "ExperimentExposureSegmentsQuery":
                raise error
            return execute_hogql_query(**kwargs)

        runner_module = ExperimentExposuresQueryRunner.__module__
        with (
            patch(f"{runner_module}.execute_hogql_query", side_effect=execute),
            patch(f"{runner_module}.logger") as logger,
            patch(f"{runner_module}.capture_exception") as capture_exception,
        ):
            query = self._running_exposure_query()
            responses = [
                ExperimentExposuresQueryRunner(team=self.team, query=query, user=self.user).calculate()
                for _ in range(2)
            ]

        self.assertEqual(query_types.count("ExperimentExposureSegmentsQuery"), 1)
        self.assertEqual((logger.warning.called, capture_exception.called), (logged, not logged))
        self.assertEqual([response.total_exposures for response in responses], [{"control": 90, "test": 10}] * 2)
        self.assertEqual(
            [
                (finding.code, finding.detail, set(finding.evidence))
                for response in responses
                for finding in response.health_findings or []
            ],
            2
            * [
                (
                    ExperimentExposureHealthFindingCode.SRM,
                    "The distribution of users across variants doesn't match your configured rollout percentages "
                    "(p < 0.001). This may indicate issues with randomization or data collection.",
                    {"p_value", "share_off_split"},
                )
            ],
        )

    def test_cache_key_keeps_the_flag_history_from_a_reader_who_cannot_view_the_flag(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        reader = User.objects.create_and_join(self.organization, "reader@example.com", "password")
        query = self._running_exposure_query()

        def cache_key(user: User | None) -> str:
            return ExperimentExposuresQueryRunner(team=self.team, query=query, user=user).get_cache_key()

        visible_key = cache_key(reader)
        with tags_context(access_method=AccessMethod.PERSONAL_API_KEY):
            token_key = cache_key(reader)
        AccessControl.objects.create(
            team=self.team, resource="feature_flag", resource_id=str(self.feature_flag.id), access_level="none"
        )
        hidden_key = cache_key(reader)

        self.assertNotEqual(hidden_key, visible_key)
        self.assertEqual(cache_key(None), hidden_key)
        self.assertEqual(token_key, hidden_key)

    @parameterized.expand([("filter_on", True, False), ("filter_off", False, True)])
    def test_cache_key_follows_the_test_account_filters_only_when_the_query_applies_them(
        self, _name: str, filter_test_accounts: bool, same_key: bool
    ) -> None:
        self.experiment.exposure_criteria = {"filterTestAccounts": filter_test_accounts}
        query = self._running_exposure_query()

        def cache_key() -> str:
            return ExperimentExposuresQueryRunner(team=self.team, query=query).get_cache_key()

        self.team.test_account_filters = [{"key": "$ip", "value": "1.2.3.4", "operator": "is_not", "type": "event"}]
        self.team.save()
        before = cache_key()
        self.team.test_account_filters = [{"key": "$ip", "value": "5.6.7.8", "operator": "is_not", "type": "event"}]
        self.team.save()

        self.assertEqual(cache_key() == before, same_key)

    def _limit(self, resource: QuotaResource, days: int = 1) -> None:
        add_limited_team_tokens(
            resource,
            {self.team.api_token: int((datetime.now(UTC) + timedelta(days=days)).timestamp())},
            QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY,
        )

    @parameterized.expand(
        [
            ("running_events", QuotaResource.EVENTS, None, (True, False, False)),
            ("running_feature_flags", QuotaResource.FEATURE_FLAG_REQUESTS, None, (True, False, False)),
            ("ended", QuotaResource.EVENTS, datetime(2024, 1, 7, tzinfo=UTC), (True, True, True)),
        ]
    )
    def test_cache_key_follows_the_billing_limits(
        self, _name: str, resource: QuotaResource, end_date: datetime | None, expected: tuple[bool, bool, bool]
    ) -> None:
        query = self._running_exposure_query()
        self.experiment.end_date = end_date
        self.experiment.save()

        def cache_key() -> str:
            return ExperimentExposuresQueryRunner(team=self.team, query=query).get_cache_key()

        before = cache_key()
        with patch("ee.billing.quota_limiting.get_client", side_effect=ConnectionError("Redis is unavailable")):
            unreadable = cache_key()
        self._limit(resource)
        limited = cache_key()
        self._limit(resource, days=2)

        self.assertEqual((unreadable == before, limited == before, cache_key() == limited), expected)

    @parameterized.expand(
        [
            ("events", QuotaResource.EVENTS, ExperimentExposureHealthFindingCode.EVENTS_BILLING_LIMIT),
            (
                "feature_flags",
                QuotaResource.FEATURE_FLAG_REQUESTS,
                ExperimentExposureHealthFindingCode.FEATURE_FLAGS_BILLING_LIMIT,
            ),
        ]
    )
    def test_billing_limit_names_the_cause_of_zero_exposures(
        self, _name: str, resource: QuotaResource, expected: ExperimentExposureHealthFindingCode
    ) -> None:
        query = self._running_exposure_query()

        with time_machine.travel("2024-01-02T01:00:00Z", tick=False):
            self._limit(resource)
            response = ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual(
            [(finding.code, finding.subcode) for finding in response.health_findings or []],
            [(expected, None)],
        )

    @parameterized.expand(
        [
            ("first_day", "2024-01-01T23:00:00Z", None, None, []),
            (
                "after_a_day",
                "2024-01-02T01:00:00Z",
                None,
                None,
                [(ExperimentExposureHealthFindingCode.ZERO_EXPOSURES, "flag_not_called")],
            ),
            (
                "after_a_day_with_flag_calls",
                "2024-01-02T01:00:00Z",
                datetime(2024, 1, 1, 12, tzinfo=UTC),
                None,
                [(ExperimentExposureHealthFindingCode.ZERO_EXPOSURES, "calls_not_counted")],
            ),
            ("first_day_after_a_launch_with_an_earlier_start_date", "2024-01-02T01:00:00Z", None, 12, []),
            (
                "after_a_day_from_a_launch_with_an_earlier_start_date",
                "2024-01-02T13:00:00Z",
                None,
                12,
                [(ExperimentExposureHealthFindingCode.ZERO_EXPOSURES, "flag_not_called")],
            ),
            (
                "launch_hidden_from_a_reader_without_the_flag_history",
                "2024-01-02T01:00:00Z",
                None,
                12,
                [(ExperimentExposureHealthFindingCode.ZERO_EXPOSURES, "flag_not_called")],
                False,
            ),
            (
                "launch_lookup_fails",
                "2024-01-02T01:00:00Z",
                None,
                12,
                [(ExperimentExposureHealthFindingCode.ZERO_EXPOSURES, "flag_not_called")],
                True,
                True,
            ),
        ]
    )
    def test_zero_exposures_finding_waits_a_day_and_names_the_flag_calls(
        self,
        _name: str,
        now: str,
        last_called_at: datetime | None,
        launched_hours_after_start: int | None,
        expected: list[tuple[ExperimentExposureHealthFindingCode, str]],
        reads_flag_history: bool = True,
        launch_lookup_fails: bool = False,
    ) -> None:
        self.feature_flag.last_called_at = last_called_at
        self.feature_flag.save()
        if launched_hours_after_start is not None:
            launched_at = datetime(2024, 1, 1, tzinfo=UTC) + timedelta(hours=launched_hours_after_start)
            ActivityLog.objects.create(
                team_id=self.team.id,
                scope="Experiment",
                item_id=str(self.experiment.id),
                activity="updated",
                detail={"changes": [{"field": "start_date", "before": None, "after": launched_at.isoformat()}]},
                created_at=launched_at,
            )
        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            start_date=self.experiment.start_date.isoformat(),
            end_date=None,
            exposure_criteria=self.experiment.exposure_criteria,
        )

        lookup = patch(
            "products.experiments.backend.models.experiment.ActivityLog.objects.filter",
            side_effect=OperationalError("the activity log is unavailable"),
        )
        with time_machine.travel(now, tick=False), lookup if launch_lookup_fails else nullcontext():
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=query, user=self.user if reads_flag_history else None
            ).calculate()

        self.assertEqual(response.total_exposures, {"control": 0, "test": 0})
        self.assertEqual([(finding.code, finding.subcode) for finding in response.health_findings or []], expected)

    @parameterized.expand(
        [
            (
                "test_accounts_exposed",
                0,
                2,
                LEAVES_OUT_TEST_ACCOUNTS,
                "2024-01-07T12:00:00Z",
                [
                    (
                        ExperimentExposureHealthFindingCode.ZERO_EXPOSURES,
                        "calls_not_counted",
                        "No users exposed: the test account filter removes all of them",
                        2,
                    )
                ],
            ),
            (
                "nobody_exposed",
                0,
                0,
                LEAVES_OUT_TEST_ACCOUNTS,
                "2024-01-07T12:00:00Z",
                [
                    (
                        ExperimentExposureHealthFindingCode.ZERO_EXPOSURES,
                        "calls_not_counted",
                        "No users exposed, although the feature flag is called",
                        0,
                    )
                ],
            ),
            (
                "few_users_counted",
                3,
                100,
                KEEPS_MATCHING_USERS,
                "2024-01-07T12:00:00Z",
                [
                    (
                        ExperimentExposureHealthFindingCode.TEST_ACCOUNT_FILTER_REMOVES_EXPOSURES,
                        None,
                        "The test account filter removes most exposed users",
                        103,
                    )
                ],
            ),
            ("few_users_counted_in_the_first_day", 3, 100, KEEPS_MATCHING_USERS, "2024-01-01T23:00:00Z", []),
            ("few_users_counted_with_only_negative_filters", 3, 100, LEAVES_OUT_TEST_ACCOUNTS, LATER, []),
            ("few_users_counted_with_only_a_hogql_filter", 3, 100, HOGQL_FILTER, LATER, []),
        ]
    )
    def test_counts_the_users_that_the_test_account_filter_removes(
        self,
        _name: str,
        users: int,
        test_accounts: int,
        test_account_filter: dict[str, Any],
        now: str,
        expected: list[tuple[ExperimentExposureHealthFindingCode, str | None, str, int | None]],
    ) -> None:
        self._expose_users_behind_a_test_account_filter(users, test_accounts, test_account_filter)
        query_types: list[str] = []

        def execute(**kwargs: Any) -> Any:
            query_types.append(kwargs["query_type"])
            return execute_hogql_query(**kwargs)

        runner_module = ExperimentExposuresQueryRunner.__module__
        with (
            time_machine.travel(now, tick=False),
            patch(f"{runner_module}.execute_hogql_query", side_effect=execute),
        ):
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=self._running_exposure_query(), user=self.user
            ).calculate()

        self.assertEqual(
            [
                (
                    finding.code,
                    finding.subcode,
                    finding.title,
                    finding.evidence.get("exposed_without_test_account_filter"),
                )
                for finding in response.health_findings or []
            ],
            expected,
        )
        self.assertEqual(
            "ExperimentExposuresWithoutTestAccountFilterQuery" in query_types,
            any(count is not None for *_, count in expected),
        )

    @parameterized.expand(
        [
            ("a_variant_without_a_share", {"active": True, "control": 0}, "variant_not_served"),
            ("the_flag_is_off", {"active": False, "control": 50}, "flag_off"),
        ]
    )
    def test_reports_users_first_exposed_in_a_variant_that_the_flag_no_longer_serves(
        self, _name: str, flag_setup: dict[str, Any], subcode: str
    ) -> None:
        self.feature_flag.filters = {
            **self.feature_flag.filters,
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": flag_setup["control"]},
                    {"key": "test", "rollout_percentage": 100 - flag_setup["control"]},
                ]
            },
        }
        self.feature_flag.active = flag_setup["active"]
        with time_machine.travel("2024-01-03T10:00:00Z", tick=False):
            self.feature_flag.save()
        # After the day of the save, only "control" arrives, a value that the flag can't have returned.
        for day, variant, users in [
            ("2024-01-02", "test", 10),
            ("2024-01-02", "control", 10),
            ("2024-01-04", "control", 12),
        ]:
            for i in range(users):
                _create_event(
                    distinct_id=f"{day}_{variant}_{i}",
                    event="$feature_flag_called",
                    timestamp=f"{day}T10:00:00Z",
                    properties={"$feature_flag_response": variant, "$feature_flag": self.feature_flag.key},
                    team=self.team,
                )
        flush_persons_and_events()

        with time_machine.travel(LATER, tick=False):
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=self._running_exposure_query(), user=self.user
            ).calculate()

        self.assertEqual(
            [
                (finding.code, finding.subcode, finding.severity, finding.evidence.get("unserved_exposed_count"))
                for finding in response.health_findings or []
                if finding.code == ExperimentExposureHealthFindingCode.UNSERVED_VARIANT_EXPOSURES
            ],
            [
                (
                    ExperimentExposureHealthFindingCode.UNSERVED_VARIANT_EXPOSURES,
                    subcode,
                    ExperimentExposureHealthFindingSeverity.WARNING,
                    12,
                )
            ],
        )

    @parameterized.expand([("direct", False, True), ("precomputed", True, False)])
    @time_machine.travel(LATER, tick=False)
    def test_compares_the_count_without_the_filter_only_with_direct_exposures(
        self, _name: str, use_precomputation: bool, compared: bool
    ) -> None:
        self._setup_precomputation_test(use_precomputation)
        self._expose_users_behind_a_test_account_filter(3, 100, KEEPS_MATCHING_USERS)
        self._save_experiment_with_precomputation(self.experiment, use_precomputation)
        query_types: list[str] = []

        def execute(**kwargs: Any) -> Any:
            query_types.append(kwargs["query_type"])
            return execute_hogql_query(**kwargs)

        with patch(f"{ExperimentExposuresQueryRunner.__module__}.execute_hogql_query", side_effect=execute):
            response = ExperimentExposuresQueryRunner(
                team=self.team, query=self._running_exposure_query(), user=self.user
            ).calculate()

        self.assertEqual("ExperimentExposuresWithoutTestAccountFilterQuery" in query_types, compared)
        self.assertEqual(
            [finding.code for finding in response.health_findings or []],
            [ExperimentExposureHealthFindingCode.TEST_ACCOUNT_FILTER_REMOVES_EXPOSURES] if compared else [],
        )

    @parameterized.expand([("counted", None), ("timed_out", ClickHouseQueryTimeOut())])
    @time_machine.travel(LATER, tick=False)
    def test_recalculating_reuses_the_count_without_the_filter(self, _name: str, error: Exception | None) -> None:
        self._expose_users_behind_a_test_account_filter(3, 100, KEEPS_MATCHING_USERS)
        query = self._running_exposure_query()
        counts: list[str] = []

        def execute(**kwargs: Any) -> Any:
            if kwargs["query_type"] == "ExperimentExposuresWithoutTestAccountFilterQuery":
                counts.append(kwargs["query_type"])
                if error:
                    raise error
            return execute_hogql_query(**kwargs)

        with patch(f"{ExperimentExposuresQueryRunner.__module__}.execute_hogql_query", side_effect=execute):
            for _ in range(2):
                ExperimentExposuresQueryRunner(team=self.team, query=query, user=self.user).calculate()

        self.assertEqual(len(counts), 1)

    @time_machine.travel(LATER, tick=False)
    def test_a_reader_denied_a_property_gets_their_own_count_without_the_filter(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self._expose_users_behind_a_test_account_filter(0, 100, KEEPS_MATCHING_USERS, {"plan": "paid"})
        exposure_config = ExperimentEventExposureConfig(
            event="$feature_flag_called",
            properties=[{"key": "plan", "operator": "exact", "value": "paid", "type": "event"}],
        )
        self.experiment.exposure_criteria = {
            "filterTestAccounts": True,
            "exposure_config": exposure_config.model_dump(mode="json"),
        }
        query = self._running_exposure_query()

        def exposed_without_the_filter() -> list[int | None]:
            response = ExperimentExposuresQueryRunner(team=self.team, query=query, user=self.user).calculate()
            return [
                finding.evidence.get("exposed_without_test_account_filter")
                for finding in response.health_findings or []
            ]

        self.assertEqual(exposed_without_the_filter(), [100])

        plan = PropertyDefinition.objects.create(team=self.team, name="plan", type=PropertyDefinition.Type.EVENT)
        upsert_property_access_control(
            team_id=self.team.id,
            created_by_id=self.user.id,
            input=UpsertPropertyAccessControlInput(
                property_definition_id=str(plan.id),
                access_level=PropertyAccessLevel.NONE,
                organization_member_id=self.organization_membership.id,
            ),
        )

        self.assertEqual(exposed_without_the_filter(), [0])

    @parameterized.expand([("direct", False), ("precomputed", True)])
    @time_machine.travel("2024-01-07T12:00:00Z", tick=False)
    def test_srm_returns_none_when_insufficient_samples(self, _name, use_precomputation):
        self._setup_precomputation_test(use_precomputation)
        ff_property = f"$feature/{self.feature_flag.key}"

        journeys = {}
        for i in range(40):
            journeys[f"user_control_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "control",
                        ff_property: "control",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]
            journeys[f"user_test_{i}"] = [
                {
                    "event": "$feature_flag_called",
                    "timestamp": "2024-01-02",
                    "properties": {
                        "$feature_flag_response": "test",
                        ff_property: "test",
                        "$feature_flag": self.feature_flag.key,
                    },
                },
            ]

        journeys_for(journeys, self.team)
        flush_persons_and_events()

        self._save_experiment_with_precomputation(self.experiment, use_precomputation)

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat(),
            exposure_criteria=self.experiment.exposure_criteria,
        )

        response = ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        # 80 total exposures < 100 minimum
        self.assertEqual(response.total_exposures["control"], 40)
        self.assertEqual(response.total_exposures["test"], 40)
        self.assertIsNone(response.sample_ratio_mismatch)

    def test_srm_calculation_adjusts_for_holdout(self):
        holdout_dict = {
            "id": 123,
            "name": "Test Holdout",
            "filters": [{"properties": [], "rollout_percentage": 20}],
        }

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            holdout=holdout_dict,
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat(),
            exposure_criteria=self.experiment.exposure_criteria,
        )

        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)

        # With 20% holdout, control/test share remaining 80% → 40% each.
        # The holdout itself is no longer in total_exposures (WHERE IN drops it).
        # 100 total exposed users at 50:50 = perfectly balanced for the adjusted rollouts.
        total_exposures = {"control": 50, "test": 50}

        result = runner._calculate_srm(total_exposures)

        assert result is not None
        # Holdout is dropped from rollout_percentages → not in result.expected
        assert "control" in result.expected
        assert "test" in result.expected
        assert query.holdout is not None
        assert f"holdout-{query.holdout.id}" not in result.expected
        # After dropping holdout, control and test each have 40% raw rollout (50% × 80%).
        # The chi-square normalises those equal shares against total_observed=100, so
        # expected["control"] = expected["test"] = (40/80) * 100 = 50.0.
        self.assertAlmostEqual(result.expected["control"], 50.0)
        self.assertAlmostEqual(result.expected["test"], 50.0)
        # 50:50 of 100 total = 50:50, matches adjusted rollouts exactly → p_value=1.0
        self.assertEqual(result.p_value, 1.0)

    def test_srm_excludes_variant_with_zero_rollout_percentage(self):
        """SRM should exclude variants with 0% rollout from calculation"""
        # Create feature flag with 3 variants: control 50%, test 50%, disabled 0%
        feature_flag_with_disabled = FeatureFlag.objects.create(
            name="Test flag with disabled variant",
            key="test-flag-disabled",
            team=self.team,
            filters={
                "groups": [{"properties": [], "rollout_percentage": None}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                        {"key": "disabled", "rollout_percentage": 0},
                    ]
                },
            },
            created_by=self.user,
        )

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(feature_flag_with_disabled),
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat(),
            exposure_criteria=self.experiment.exposure_criteria,
        )

        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)
        # disabled variant has 0% rollout, so in practice would have 0 samples
        total_exposures = {"control": 50, "test": 50}

        result = runner._calculate_srm(total_exposures)

        assert result is not None
        # Only control and test should be in expected
        self.assertEqual(len(result.expected), 2)
        self.assertIn("control", result.expected)
        self.assertIn("test", result.expected)
        # Balanced 50/50 should have p-value = 1.0
        self.assertEqual(result.p_value, 1.0)

    def test_srm_with_zero_observed_samples(self):
        """SRM should handle variant with 0 observed samples but >0 expected"""
        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=self.experiment.id,
            experiment_name=self.experiment.name,
            feature_flag=model_to_dict(self.feature_flag),
            start_date=self.experiment.start_date.isoformat(),
            end_date=self.experiment.end_date.isoformat(),
            exposure_criteria=self.experiment.exposure_criteria,
        )

        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)
        # test variant has 0 samples but 50% expected rollout
        total_exposures = {"control": 100, "test": 0}

        result = runner._calculate_srm(total_exposures)

        assert result is not None
        # Should detect severe mismatch (100/0 vs expected 50/50)
        self.assertLess(result.p_value, 0.001)

    def test_srm_handles_zero_rollout_variant_with_observed_samples(self):
        """
        Test that SRM calculation handles the case where a 0% rollout variant
        has observed samples in the data (edge case/data quality issue).

        This reproduces the bug where scipy.chisquare() fails due to
        sum(observed) ≠ sum(expected) tolerance error.
        """
        # Create feature flag with a disabled variant (0% rollout)
        feature_flag = FeatureFlag.objects.create(
            name="Test flag with disabled variant",
            key="test-flag-with-disabled",
            team=self.team,
            filters={
                "groups": [{"properties": [], "rollout_percentage": None}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                        {"key": "disabled", "rollout_percentage": 0},  # 0% rollout
                    ]
                },
            },
            created_by=self.user,
        )

        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 10),
        )

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=model_to_dict(feature_flag),
            start_date=experiment.start_date.isoformat(),
            end_date=experiment.end_date.isoformat(),
            exposure_criteria=experiment.exposure_criteria,
        )

        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)

        # THE BUG SCENARIO:
        # Disabled variant has 0% rollout but somehow has observed samples
        # This can happen due to:
        # - Race conditions during feature flag updates
        # - Data quality issues
        # - Bucketing edge cases
        total_exposures = {
            "control": 50,
            "test": 50,
            "disabled": 1,  # 0% rollout variant with 1 sample!
        }

        # Without fix: This raises ValueError from scipy.chisquare
        # With fix: Should handle gracefully by excluding disabled from total
        result = runner._calculate_srm(total_exposures)

        # Should successfully calculate SRM for control and test only
        self.assertIsNotNone(result)
        assert result is not None  # for mypy
        self.assertIsNotNone(result.p_value)

        # Expected counts should only include control and test
        self.assertEqual(len(result.expected), 2)
        self.assertIn("control", result.expected)
        self.assertIn("test", result.expected)
        self.assertNotIn("disabled", result.expected)

        # Expected should be calculated from 100 total (excluding disabled)
        # Not 101 total (including disabled)
        self.assertAlmostEqual(result.expected["control"], 50.0, places=1)
        self.assertAlmostEqual(result.expected["test"], 50.0, places=1)

        # P-value should be 1.0 (perfect match after excluding disabled)
        self.assertAlmostEqual(result.p_value, 1.0, places=2)

    def test_srm_handles_variant_with_zero_exposures_missing_from_total(self):
        """
        Test that SRM calculation handles the case where a variant with non-zero
        rollout percentage has zero exposures and is therefore missing from
        total_exposures entirely.

        This reproduces the bug where scipy.chisquare() fails with:
        ValueError: sum of observed frequencies must agree with sum of expected frequencies
        """
        # Create feature flag with 3 variants
        feature_flag = FeatureFlag.objects.create(
            name="Test flag with 3 variants",
            key="test-flag-three-variants",
            team=self.team,
            filters={
                "groups": [{"properties": [], "rollout_percentage": None}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 45},
                        {"key": "test", "rollout_percentage": 45},
                        {"key": "variant_c", "rollout_percentage": 10},
                    ]
                },
            },
            created_by=self.user,
        )

        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 10),
        )

        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=model_to_dict(feature_flag),
            start_date=experiment.start_date.isoformat(),
            end_date=experiment.end_date.isoformat(),
            exposure_criteria=experiment.exposure_criteria,
        )

        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)

        # THE BUG SCENARIO:
        # variant_c has 10% rollout but 0 exposures, so it's missing from total_exposures
        # Without fix: sum(observed)=150, sum(expected)=135 → 11.1% mismatch → ValueError
        total_exposures = {
            "control": 80,
            "test": 70,
            # "variant_c" is missing because it has 0 exposures!
        }

        result = runner._calculate_srm(total_exposures)

        self.assertIsNotNone(result)
        assert result is not None  # for mypy

        # All 3 variants should be in expected (including variant_c with 0 observed)
        self.assertEqual(len(result.expected), 3)
        self.assertIn("control", result.expected)
        self.assertIn("test", result.expected)
        self.assertIn("variant_c", result.expected)

        # Expected should be based on 150 total (80+70+0) distributed by rollout %
        self.assertAlmostEqual(result.expected["control"], 150 * 0.45, places=1)  # 67.5
        self.assertAlmostEqual(result.expected["test"], 150 * 0.45, places=1)  # 67.5
        self.assertAlmostEqual(result.expected["variant_c"], 150 * 0.10, places=1)  # 15.0

        # Should detect mismatch since variant_c has 0 observed but 15 expected
        self.assertLess(result.p_value, 0.01)

    def test_bias_risk_skipped_when_experiment_has_ended(self):
        feature_flag = FeatureFlag.objects.create(
            name="Test flag (uneven)",
            key="test-bias-stopped",
            team=self.team,
            filters={
                "groups": [{"properties": [], "rollout_percentage": None}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 80},
                        {"key": "test", "rollout_percentage": 20},
                    ]
                },
            },
            created_by=self.user,
        )
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 7),
        )

        total_exposures = {"control": 800, "test": 200, MULTIPLE_VARIANT_KEY: 20}

        def _runner(end_date: str | None, as_of: str | None = None) -> ExperimentExposuresQueryRunner:
            query = ExperimentExposureQuery(
                kind="ExperimentExposureQuery",
                experiment_id=experiment.id,
                experiment_name=experiment.name,
                feature_flag=model_to_dict(feature_flag),
                start_date=experiment.start_date.isoformat(),
                end_date=end_date,
                as_of=as_of,
                exposure_criteria=experiment.exposure_criteria,
            )
            return ExperimentExposuresQueryRunner(team=self.team, query=query)

        # The running/stopped decision is read from the query, not the model — the experiment row is
        # left ended throughout. Query end_date set -> reads as stopped, warning skipped.
        self.assertIsNone(
            _runner(experiment.end_date.isoformat())._evaluate_bias_risk(
                total_exposures, MultipleVariantHandling.EXCLUDE
            )
        )

        # Query end_date cleared -> reads as running, warning evaluated.
        for as_of in (None, "2024-01-05T00:00:00+00:00"):
            risk = _runner(None, as_of)._evaluate_bias_risk(total_exposures, MultipleVariantHandling.EXCLUDE)
            assert risk is not None
            self.assertGreater(risk.multiple_variant_percentage, 0)

    @parameterized.expand(
        [
            ("end_date_only", datetime(2024, 1, 10), None, datetime(2024, 1, 10)),
            ("as_of_on_running_experiment", None, datetime(2024, 1, 12), datetime(2024, 1, 12)),
            ("as_of_before_end_date", datetime(2024, 1, 14), datetime(2024, 1, 12), datetime(2024, 1, 12)),
            ("as_of_after_end_date", datetime(2024, 1, 10), datetime(2024, 1, 12), datetime(2024, 1, 10)),
            ("as_of_after_now_clamps_to_now", None, datetime(9999, 12, 31), datetime(2024, 1, 15)),
            ("as_of_before_start_date_is_ignored", None, datetime(2023, 12, 20), datetime(2024, 1, 15)),
        ]
    )
    @time_machine.travel("2024-01-15T00:00:00Z", tick=False)
    def test_date_range_follows_query_not_model(
        self,
        _name: str,
        query_end: datetime | None,
        query_as_of: datetime | None,
        expected_date_to: datetime,
    ) -> None:
        # The result is cached under a key hashed from the query (see get_cache_payload), so the window
        # must come from the query — not live model state. A query whose end_date differs from the
        # model's must yield the query's window, or the cache key would describe a window the result
        # wasn't computed for.
        feature_flag = self.create_feature_flag(key="stateless-window")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 31),
        )
        utc = ZoneInfo("UTC")
        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=model_to_dict(feature_flag),
            start_date=experiment.start_date.isoformat(),
            end_date=query_end.replace(tzinfo=utc).isoformat() if query_end else None,
            as_of=query_as_of.replace(tzinfo=utc).isoformat() if query_as_of else None,
            exposure_criteria=experiment.exposure_criteria,
        )
        runner = ExperimentExposuresQueryRunner(team=self.team, query=query)
        date_to = runner._get_date_range().date_to
        assert date_to is not None
        assert datetime.fromisoformat(date_to) == expected_date_to.replace(tzinfo=utc)

    @parameterized.expand(
        [
            ("naive", "2024-01-10T00:00:00", "2024-01-31T00:00:00+00:00"),
            ("malformed", "not-a-date", "2024-01-31T00:00:00+00:00"),
            ("naive_end_date", "2024-01-10T00:00:00+00:00", "2024-01-31T00:00:00"),
        ]
    )
    def test_invalid_as_of_is_a_validation_error(self, _name: str, as_of: str, end_date: str) -> None:
        feature_flag = self.create_feature_flag(key="invalid-as-of")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 31),
        )
        query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=model_to_dict(feature_flag),
            start_date=experiment.start_date.isoformat(),
            end_date=end_date,
            as_of=as_of,
            exposure_criteria=experiment.exposure_criteria,
        )
        with self.assertRaises(ValidationError):
            ExperimentExposuresQueryRunner(team=self.team, query=query)
