import json
import datetime as dt
from typing import Any, Optional, cast

import pytest
import time_machine
from unittest import mock

import requests
import structlog
from botocore.credentials import Credentials
from tenacity import wait_none

from products.warehouse_sources.sources.aws_cost_explorer import aws_cost_explorer
from products.warehouse_sources.sources.aws_cost_explorer._config import AwsCostExplorerSourceConfig
from products.warehouse_sources.sources.aws_cost_explorer.aws_cost_explorer import (
    GENERIC_VALIDATION_ERROR,
    TRANSIENT_VALIDATION_ERROR,
    VALIDATION_ERROR_MESSAGES,
    AwsCostExplorerError,
    AwsCostExplorerResumeConfig,
    AwsCostExplorerThrottledError,
    build_payload,
    error_for_response,
    get_rows,
    resolve_start_date,
    send_operation,
    validate_credentials,
)
from products.warehouse_sources.sources.aws_cost_explorer.settings import (
    AWS_COST_EXPLORER_ENDPOINTS,
    FORECAST_METRICS,
    RESERVATION_SERVICES,
    SAVINGS_PLANS_TYPES,
)
from products.warehouse_sources.sources.aws_cost_explorer.source import AwsCostExplorerSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import DriveResult, RecordedRequest, ScriptedResponse, SourceDriver

CREDENTIALS = Credentials("key", "secret")

LOGGER = structlog.get_logger()

COST_DAILY = AWS_COST_EXPLORER_ENDPOINTS["cost_and_usage_daily"]
SAVINGS_PLANS = AWS_COST_EXPLORER_ENDPOINTS["savings_plans_utilization_daily"]
WITH_RESOURCES = AWS_COST_EXPLORER_ENDPOINTS["cost_and_usage_with_resources_daily"]


def without_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the throttling retry's behaviour but drop its wait, so tests stay fast."""
    monkeypatch.setattr(cast(Any, send_operation).retry, "wait", wait_none())


class FakeResumeManager(ResumableSourceManager[AwsCostExplorerResumeConfig]):
    def __init__(self, state: Optional[AwsCostExplorerResumeConfig] = None) -> None:
        self.state = state
        self.saved: list[AwsCostExplorerResumeConfig] = []
        self.cleared = False

    def can_resume(self) -> bool:
        return self.state is not None

    def load_state(self) -> Optional[AwsCostExplorerResumeConfig]:
        return self.state

    def save_state(self, data: AwsCostExplorerResumeConfig) -> None:
        self.saved.append(data)

    def clear_state(self) -> None:
        self.cleared = True


def make_response(
    status_code: int, payload: Optional[dict[str, Any]] = None, headers: Optional[dict[str, str]] = None
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    response._content = json.dumps(payload if payload is not None else {}).encode()
    return response


def cost_page(groups: list[dict[str, Any]], next_page_token: Optional[str] = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2024-03-01", "End": "2024-03-02"},
                "Estimated": False,
                "Groups": groups,
                "Total": {},
            }
        ]
    }
    if next_page_token is not None:
        body["NextPageToken"] = next_page_token
    return body


class TestResolveStartDate:
    END = dt.date(2024, 6, 1)

    def test_defaults_to_a_year_back_when_no_start_date_is_configured(self) -> None:
        assert resolve_start_date(None, COST_DAILY, False, None, self.END) == dt.date(2023, 6, 2)

    @pytest.mark.parametrize(
        "watermark",
        [
            "2024-05-20",
            dt.date(2024, 5, 20),
            dt.datetime(2024, 5, 20, 13, 45, tzinfo=dt.UTC),
        ],
    )
    def test_incremental_rewinds_behind_the_watermark_to_re_read_restated_periods(self, watermark: Any) -> None:
        # AWS keeps restating recent periods, so the window has to reach back behind the cursor.
        assert resolve_start_date("2024-01-01", COST_DAILY, True, watermark, self.END) == dt.date(2024, 5, 13)

    def test_incremental_never_reaches_before_the_configured_start_date(self) -> None:
        assert resolve_start_date("2024-05-15", COST_DAILY, True, "2024-05-16", self.END) == dt.date(2024, 5, 15)

    def test_ignores_an_unparseable_watermark(self) -> None:
        assert resolve_start_date("2024-01-01", COST_DAILY, True, "not-a-date", self.END) == dt.date(2024, 1, 1)

    def test_resource_level_data_never_reaches_past_the_14_days_aws_serves(self) -> None:
        # GetCostAndUsageWithResources rejects a start date older than 14 days.
        # END is exclusive and reaches into tomorrow, so today is 2024-05-31.
        assert resolve_start_date("2024-01-01", WITH_RESOURCES, False, None, self.END) == dt.date(2024, 5, 17)


class TestBuildPayload:
    WINDOW = aws_cost_explorer.TimeWindow(start=dt.date(2024, 3, 1), end=dt.date(2024, 4, 1))

    def test_a_token_is_never_sent_to_an_operation_that_cannot_paginate(self) -> None:
        # GetSavingsPlansUtilization has no pagination; sending a token would be rejected.
        assert build_payload(SAVINGS_PLANS, self.WINDOW, "tok") == {
            "TimePeriod": {"Start": "2024-03-01", "End": "2024-04-01"},
            "Granularity": "DAILY",
        }


class TestErrorClassification:
    def test_the_error_type_header_wins_over_the_body(self) -> None:
        response = make_response(
            400,
            {"message": "nope"},
            headers={"x-amzn-ErrorType": "AccessDeniedException:http://internal.amazon.com/coral/"},
        )

        assert str(error_for_response(response)).startswith(
            "AWS Cost Explorer request failed: AccessDeniedException - nope"
        )

    def test_a_non_json_error_body_still_produces_a_usable_message(self) -> None:
        response = requests.Response()
        response.status_code = 503
        response._content = b"<html>gateway</html>"

        error = error_for_response(response)

        assert not isinstance(error, AwsCostExplorerThrottledError)
        assert "HTTP 503" in str(error)


class TestSendOperation:
    def test_throttled_calls_are_retried_until_they_succeed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without_retry_backoff(monkeypatch)
        session = mock.MagicMock(spec=requests.Session)
        session.post.side_effect = [
            make_response(400, {"__type": "LimitExceededException", "message": "slow down"}),
            make_response(200, {"ResultsByTime": []}),
        ]

        body = send_operation(session, aws_cost_explorer.Credentials("k", "s"), "GetCostAndUsage", {})

        assert body == {"ResultsByTime": []}
        assert session.post.call_count == 2

    def test_permanent_errors_are_raised_without_retrying(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without_retry_backoff(monkeypatch)
        session = mock.MagicMock(spec=requests.Session)
        session.post.return_value = make_response(400, {"__type": "AccessDeniedException", "message": "denied"})

        with pytest.raises(AwsCostExplorerError):
            send_operation(session, aws_cost_explorer.Credentials("k", "s"), "GetCostAndUsage", {})

        assert session.post.call_count == 1


class TestValidateCredentials:
    def test_missing_credentials_short_circuit_without_a_billed_request(self) -> None:
        config = AwsCostExplorerSourceConfig.from_dict({"aws_access_key_id": "", "aws_secret_access_key": "secret"})
        with mock.patch.object(aws_cost_explorer, "send_operation") as send:
            assert AwsCostExplorerSource().validate_credentials(config, team_id=1) == (
                False,
                "Enter both an AWS access key ID and a secret access key.",
            )

        send.assert_not_called()

    def test_a_successful_probe_validates(self) -> None:
        with mock.patch.object(aws_cost_explorer, "send_operation", return_value={"ResultsByTime": []}) as send:
            assert validate_credentials(CREDENTIALS) == (True, None)

        assert send.call_args[0][2] == "GetCostAndUsage"

    @pytest.mark.parametrize(
        "code,expected",
        [
            ("AccessDeniedException", VALIDATION_ERROR_MESSAGES["AccessDeniedException"]),
            ("ExpiredTokenException", VALIDATION_ERROR_MESSAGES["ExpiredTokenException"]),
            ("IncompleteSignatureException", VALIDATION_ERROR_MESSAGES["IncompleteSignatureException"]),
            ("ThrottlingException", TRANSIENT_VALIDATION_ERROR),
            ("HTTP 503", TRANSIENT_VALIDATION_ERROR),
            ("SomeUnmappedException", GENERIC_VALIDATION_ERROR),
        ],
    )
    def test_an_api_error_is_translated_instead_of_echoing_the_aws_text(self, code: str, expected: str) -> None:
        # A denial names the calling identity, so the AWS text can never reach the wizard.
        raw = (
            f"AWS Cost Explorer request failed: {code} - User: arn:aws:iam::000000000000:user/example is not authorized"
        )

        with mock.patch.object(aws_cost_explorer, "send_operation", side_effect=AwsCostExplorerError(raw, code)):
            assert validate_credentials(CREDENTIALS) == (False, expected)

    def test_a_transport_failure_does_not_leak_internals(self) -> None:
        with mock.patch.object(aws_cost_explorer, "send_operation", side_effect=requests.ConnectionError("boom")):
            assert validate_credentials(CREDENTIALS) == (
                False,
                "Could not reach the AWS Cost Explorer API",
            )


class TestGetRows:
    @pytest.fixture(autouse=True)
    def _frozen_clock(self):
        with time_machine.travel("2024-03-03T12:00:00Z", tick=False):
            yield

    def _run(
        self,
        responses: list[dict[str, Any]],
        manager: FakeResumeManager,
        endpoint: str = "cost_and_usage_daily",
        start_date: Optional[str] = "2024-03-01",
        should_use_incremental_field: bool = False,
        db_incremental_field_last_value: Any = None,
    ) -> tuple[list[list[dict[str, Any]]], mock.MagicMock]:
        with mock.patch.object(aws_cost_explorer, "send_operation", side_effect=responses) as send:
            batches = list(
                get_rows(
                    credentials=CREDENTIALS,
                    start_date=start_date,
                    endpoint=endpoint,
                    resumable_source_manager=manager,
                    should_use_incremental_field=should_use_incremental_field,
                    db_incremental_field_last_value=db_incremental_field_last_value,
                    logger=LOGGER,
                )
            )
        return batches, send

    def test_a_saved_state_resumes_the_same_window_at_the_saved_page(self) -> None:
        manager = FakeResumeManager(AwsCostExplorerResumeConfig(window_start="2024-03-01", next_page_token="page-7"))

        _, send = self._run([cost_page([{"Keys": ["AmazonS3", "1"], "Metrics": {}}])], manager)

        assert send.call_count == 1
        assert send.call_args_list[0][0][3]["NextPageToken"] == "page-7"

    def test_a_stale_saved_window_restarts_the_range_rather_than_skipping_data(self) -> None:
        # The window list shifts whenever the incremental watermark moves, so a token from a
        # window that no longer exists must not silently skip the windows before it.
        manager = FakeResumeManager(AwsCostExplorerResumeConfig(window_start="2019-01-01", next_page_token="stale"))

        _, send = self._run([cost_page([{"Keys": ["AmazonS3", "1"], "Metrics": {}}])], manager)

        assert send.call_args_list[0][0][3]["TimePeriod"] == {"Start": "2024-03-01", "End": "2024-03-04"}
        assert "NextPageToken" not in send.call_args_list[0][0][3]

    def test_an_incremental_run_asks_aws_only_for_the_restated_tail(self) -> None:
        manager = FakeResumeManager()

        _, send = self._run(
            [cost_page([])],
            manager,
            start_date="2023-01-01",
            should_use_incremental_field=True,
            db_incremental_field_last_value="2024-03-01",
        )

        assert send.call_count == 1
        assert send.call_args_list[0][0][3]["TimePeriod"] == {"Start": "2024-02-23", "End": "2024-03-04"}

    def test_an_operation_without_pagination_issues_exactly_one_request_per_window(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run(
            [
                {
                    "SavingsPlansUtilizationsByTime": [
                        {
                            "TimePeriod": {"Start": "2024-03-01", "End": "2024-03-02"},
                            "Utilization": {"TotalCommitment": "10"},
                        }
                    ],
                    # A stray token must not restart the loop for an unpaginated operation.
                    "NextPageToken": "ignored",
                }
            ],
            manager,
            endpoint="savings_plans_utilization_daily",
        )

        assert send.call_count == 1
        assert batches[0][0]["total_commitment"] == 10.0

    def test_nothing_is_requested_when_the_watermark_is_already_current(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run([], manager, start_date="2024-03-04")

        assert batches == []
        assert send.call_count == 0
        assert manager.cleared is True

    def test_resource_costs_are_filtered_to_the_services_listed_for_the_window(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run(
            [
                {"DimensionValues": [{"Value": "Amazon Simple Storage Service"}, {"Value": "AWS Lambda"}]},
                cost_page(
                    [{"Keys": ["AWS Lambda", "arn:aws:lambda:us-east-1:000000000000:function:f"], "Metrics": {}}]
                ),
            ],
            manager,
            endpoint="cost_and_usage_with_resources_daily",
        )

        assert [call[0][2] for call in send.call_args_list] == ["GetDimensionValues", "GetCostAndUsageWithResources"]
        assert send.call_args_list[1][0][3]["Filter"] == {
            "Dimensions": {"Key": "SERVICE", "Values": ["Amazon Simple Storage Service", "AWS Lambda"]}
        }
        assert batches[0][0]["resource_id"] == "arn:aws:lambda:us-east-1:000000000000:function:f"

    def test_a_window_without_services_skips_the_resource_request(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run([{"DimensionValues": []}], manager, endpoint="cost_and_usage_with_resources_daily")

        assert batches == []
        assert send.call_count == 1

    def test_dimension_values_are_listed_per_dimension_with_their_attributes(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run(
            [
                {"DimensionValues": [{"Value": "111111111111", "Attributes": {"description": "0010"}}]},
                {"DimensionValues": [{"Value": "AWS Lambda", "Attributes": {}}]},
                {"DimensionValues": [{"Value": "us-east-1", "Attributes": {}}]},
            ],
            manager,
            endpoint="dimension_values",
        )

        assert [call[0][3]["Dimension"] for call in send.call_args_list] == ["LINKED_ACCOUNT", "SERVICE", "REGION"]
        assert "Granularity" not in send.call_args_list[0][0][3]
        assert batches == [
            [{"dimension": "LINKED_ACCOUNT", "value": "111111111111", "description": "0010"}],
            [{"dimension": "SERVICE", "value": "AWS Lambda"}],
            [{"dimension": "REGION", "value": "us-east-1"}],
        ]

    def test_a_saved_dimension_resumes_at_that_dimension_and_page(self) -> None:
        manager = FakeResumeManager(
            AwsCostExplorerResumeConfig(window_start="2024-03-01", next_page_token="page-2", slice_key="SERVICE")
        )

        _, send = self._run([{"DimensionValues": []}, {"DimensionValues": []}], manager, endpoint="dimension_values")

        assert [(call[0][3]["Dimension"], call[0][3].get("NextPageToken")) for call in send.call_args_list] == [
            ("SERVICE", "page-2"),
            ("REGION", None),
        ]

    def test_savings_plans_coverage_walks_its_next_token_pages(self) -> None:
        manager = FakeResumeManager()

        def coverage_page(day: str, next_token: Optional[str]) -> dict[str, Any]:
            body: dict[str, Any] = {
                "SavingsPlansCoverages": [
                    {
                        "Attributes": {},
                        "Coverage": {"CoveragePercentage": "40", "OnDemandCost": "6"},
                        "TimePeriod": {"Start": day, "End": "2024-03-03"},
                    }
                ]
            }
            if next_token:
                body["NextToken"] = next_token
            return body

        batches, send = self._run(
            [coverage_page("2024-03-01", "page-2"), coverage_page("2024-03-02", None)],
            manager,
            endpoint="savings_plans_coverage_daily",
        )

        assert send.call_args_list[1][0][3]["NextToken"] == "page-2"
        assert [row["coverage_percentage"] for batch in batches for row in batch] == [40.0, 40.0]
        assert batches[0][0]["on_demand_cost"] == 6.0

    def test_reservation_coverage_is_requested_and_tagged_per_service(self) -> None:
        # Without a SERVICE filter AWS reports EC2 only, so RDS and the others would go missing.
        manager = FakeResumeManager()
        coverage = {
            "CoveragesByTime": [
                {
                    "TimePeriod": {"Start": "2024-03-01", "End": "2024-03-02"},
                    "Groups": [],
                    "Total": {
                        "CoverageHours": {"ReservedHours": "18", "CoverageHoursPercentage": "75"},
                        "CoverageCost": {"OnDemandCost": "1.5"},
                    },
                }
            ]
        }

        batches, send = self._run([coverage] * 4, manager, endpoint="reservation_coverage_daily")

        services = [call[0][3]["Filter"]["Dimensions"]["Values"] for call in send.call_args_list]
        assert services == [
            ["Amazon Elastic Compute Cloud - Compute"],
            ["Amazon Relational Database Service"],
            ["Amazon ElastiCache"],
            ["Amazon Redshift"],
        ]
        assert [batch[0]["service"] for batch in batches] == [service[0] for service in services]
        row = batches[0][0]
        assert row["coverage_hours_reserved_hours"] == 18.0
        assert row["coverage_hours_coverage_hours_percentage"] == 75.0
        assert row["coverage_cost_on_demand_cost"] == 1.5

        # AWS rejects the "Unit" metric for every reservation-coverage service except EC2, which
        # is the only one with instance-size-flexible (normalized unit) reservations.
        metrics = [call[0][3]["Metrics"] for call in send.call_args_list]
        assert metrics == [
            ["Hour", "Unit", "Cost"],
            ["Hour", "Cost"],
            ["Hour", "Cost"],
            ["Hour", "Cost"],
        ]

    def test_savings_plans_details_ask_for_one_day_at_a_time_and_keep_attributes_as_labels(self) -> None:
        manager = FakeResumeManager()

        def details_page(day: str, end: str, next_token: Optional[str]) -> dict[str, Any]:
            body: dict[str, Any] = {
                "TimePeriod": {"Start": day, "End": end},
                "SavingsPlansUtilizationDetails": [
                    {
                        "SavingsPlanArn": "arn:aws:savingsplans::000000000000:savingsplan/example",
                        "Attributes": {"AccountId": "012345678901", "PaymentOption": "No Upfront"},
                        "Utilization": {"TotalCommitment": "24", "UtilizationPercentage": "50"},
                        "Savings": {"NetSavings": "3.5"},
                        "AmortizedCommitment": {"TotalAmortizedCommitment": "24"},
                    }
                ],
            }
            if next_token:
                body["NextToken"] = next_token
            return body

        batches, send = self._run(
            [
                details_page("2024-03-01", "2024-03-02", "page-2"),
                details_page("2024-03-01", "2024-03-02", None),
                details_page("2024-03-02", "2024-03-03", None),
            ],
            manager,
            endpoint="savings_plans_utilization_details_daily",
        )

        payloads = [call[0][3] for call in send.call_args_list]
        assert [payload["TimePeriod"] for payload in payloads] == [
            {"Start": "2024-03-01", "End": "2024-03-02"},
            {"Start": "2024-03-01", "End": "2024-03-02"},
            {"Start": "2024-03-02", "End": "2024-03-03"},
        ]
        assert payloads[1]["NextToken"] == "page-2"
        assert all("Granularity" not in payload for payload in payloads)
        assert [row["period_start"] for batch in batches for row in batch] == [
            dt.datetime(2024, 3, 1, tzinfo=dt.UTC),
            dt.datetime(2024, 3, 1, tzinfo=dt.UTC),
            dt.datetime(2024, 3, 2, tzinfo=dt.UTC),
        ]
        assert batches[0][0] == {
            "period_start": dt.datetime(2024, 3, 1, tzinfo=dt.UTC),
            "period_end": dt.datetime(2024, 3, 2, tzinfo=dt.UTC),
            "savings_plan_arn": "arn:aws:savingsplans::000000000000:savingsplan/example",
            "attribute_account_id": "012345678901",
            "attribute_payment_option": "No Upfront",
            "total_commitment": 24.0,
            "utilization_percentage": 50.0,
            "savings_net_savings": 3.5,
            "amortized_commitment_total_amortized_commitment": 24.0,
        }

    def test_cost_forecast_asks_for_the_days_ahead_once_per_metric(self) -> None:
        manager = FakeResumeManager()
        forecast = {
            "Total": {"Amount": "900", "Unit": "USD"},
            "ForecastResultsByTime": [
                {
                    "TimePeriod": {"Start": "2024-03-03", "End": "2024-03-04"},
                    "MeanValue": "10.5",
                    "PredictionIntervalLowerBound": "9",
                    "PredictionIntervalUpperBound": "12",
                }
            ],
        }

        # The configured start date and a watermark must not pull the forecast into the past.
        batches, send = self._run(
            [forecast] * len(FORECAST_METRICS),
            manager,
            endpoint="cost_forecast_daily",
            start_date="2023-01-01",
            should_use_incremental_field=True,
            db_incremental_field_last_value="2024-01-01",
        )

        payloads = [call[0][3] for call in send.call_args_list]
        assert [payload["Metric"] for payload in payloads] == list(FORECAST_METRICS)
        assert all(
            payload
            == {
                "TimePeriod": {"Start": "2024-03-03", "End": "2024-05-31"},
                "Granularity": "DAILY",
                "Metric": payload["Metric"],
                "PredictionIntervalLevel": 80,
            }
            for payload in payloads
        )
        assert batches[0] == [
            {
                "period_start": dt.datetime(2024, 3, 3, tzinfo=dt.UTC),
                "period_end": dt.datetime(2024, 3, 4, tzinfo=dt.UTC),
                "granularity": "DAILY",
                "metric": FORECAST_METRICS[0],
                "mean_value": 10.5,
                "prediction_interval_lower_bound": 9.0,
                "prediction_interval_upper_bound": 12.0,
            }
        ]

    @staticmethod
    def _forecast_answers(rejected: tuple[str, ...], blended_error: Optional[str] = None) -> list[Any]:
        forecast = {
            "ForecastResultsByTime": [
                {"TimePeriod": {"Start": "2024-03-03", "End": "2024-03-04"}, "MeanValue": "10.5"},
            ],
        }

        def validation_error(message: str) -> AwsCostExplorerError:
            return error_for_response(make_response(400, {"__type": "ValidationException", "message": message}))

        answers: list[Any] = []
        for metric in FORECAST_METRICS:
            if metric == "BLENDED_COST" and blended_error:
                answers.append(validation_error(blended_error))
            elif metric in rejected:
                answers.append(
                    validation_error(
                        f"Linked accounts without permissions to view discounts may not query for this metric: {metric}"
                    )
                )
            else:
                answers.append(forecast)
        return answers

    @pytest.mark.parametrize(
        "rejected,expected_metrics",
        [
            (("NET_AMORTIZED_COST", "NET_UNBLENDED_COST"), ["AMORTIZED_COST", "BLENDED_COST", "UNBLENDED_COST"]),
            (("AMORTIZED_COST", "NET_AMORTIZED_COST", "NET_UNBLENDED_COST"), ["BLENDED_COST", "UNBLENDED_COST"]),
        ],
    )
    def test_cost_forecast_skips_metrics_a_linked_account_cannot_view(
        self, rejected: tuple[str, ...], expected_metrics: list[str]
    ) -> None:
        manager = FakeResumeManager()

        batches, _ = self._run(self._forecast_answers(rejected), manager, endpoint="cost_forecast_daily")

        assert [row["metric"] for batch in batches for row in batch] == expected_metrics
        assert manager.cleared

    @pytest.mark.parametrize(
        "rejected,blended_error,expected_text",
        [
            # Every metric refused: the run fails with the error that maps to the non-retryable fix.
            (FORECAST_METRICS, None, "Linked accounts without permissions to view discounts"),
            # Any other validation error still fails the run, even next to a skippable one.
            (("NET_AMORTIZED_COST",), "Start date must be before end date", "Start date must be before end date"),
        ],
    )
    def test_cost_forecast_fails_when_no_metric_can_sync_or_aws_rejects_for_another_reason(
        self, rejected: tuple[str, ...], blended_error: Optional[str], expected_text: str
    ) -> None:
        manager = FakeResumeManager()

        with pytest.raises(AwsCostExplorerError, match=expected_text):
            self._run(self._forecast_answers(rejected, blended_error), manager, endpoint="cost_forecast_daily")

        assert not manager.cleared

    def test_rightsizing_recommendations_page_without_a_time_period_and_keep_ids_as_strings(self) -> None:
        manager = FakeResumeManager()

        def recommendations_page(resource_id: str, next_token: Optional[str]) -> dict[str, Any]:
            body: dict[str, Any] = {
                "Metadata": {"RecommendationId": "rec-1", "GenerationTimestamp": "2024-03-03T01:00:00Z"},
                "RightsizingRecommendations": [
                    {
                        "AccountId": "012345678901",
                        "CurrentInstance": {
                            "ResourceId": resource_id,
                            "InstanceName": "0010",
                            "MonthlyCost": "70.08",
                            "ResourceDetails": {"EC2ResourceDetails": {"InstanceType": "m5.large"}},
                        },
                        "RightsizingType": "TERMINATE",
                        "TerminateRecommendationDetail": {"EstimatedMonthlySavings": "70.08"},
                        "FindingReasonCodes": ["CPU_UNDER_PROVISIONED"],
                    }
                ],
            }
            if next_token:
                body["NextPageToken"] = next_token
            return body

        batches, send = self._run(
            [recommendations_page("i-0000000000000000a", "page-2"), recommendations_page("i-0000000000000000b", None)],
            manager,
            endpoint="rightsizing_recommendations",
        )

        payloads = [call[0][3] for call in send.call_args_list]
        assert payloads == [
            {"Service": "AmazonEC2", "PageSize": 1000},
            {"Service": "AmazonEC2", "PageSize": 1000, "NextPageToken": "page-2"},
        ]
        assert [row["current_instance_resource_id"] for batch in batches for row in batch] == [
            "i-0000000000000000a",
            "i-0000000000000000b",
        ]
        assert batches[0][0] == {
            "metadata_recommendation_id": "rec-1",
            "metadata_generation_timestamp": "2024-03-03T01:00:00Z",
            "account_id": "012345678901",
            "current_instance_resource_id": "i-0000000000000000a",
            "current_instance_instance_name": "0010",
            "current_instance_monthly_cost": "70.08",
            "current_instance_resource_details_ec2_resource_details_instance_type": "m5.large",
            "rightsizing_type": "TERMINATE",
            "terminate_recommendation_detail_estimated_monthly_savings": "70.08",
            "finding_reason_codes": ["CPU_UNDER_PROVISIONED"],
        }

    def test_a_saved_rightsizing_page_resumes_on_the_same_day(self) -> None:
        manager = FakeResumeManager(AwsCostExplorerResumeConfig(window_start="2024-03-03", next_page_token="page-4"))

        _, send = self._run([{"RightsizingRecommendations": []}], manager, endpoint="rightsizing_recommendations")

        assert send.call_args_list[0][0][3]["NextPageToken"] == "page-4"

    def test_reservation_purchase_recommendations_yield_a_row_per_detail_per_service(self) -> None:
        manager = FakeResumeManager()

        def recommendations(instance_type: str, monthly_savings: str) -> dict[str, Any]:
            return {
                "Metadata": {"GenerationTimestamp": "2024-03-03T01:00:00Z"},
                "Recommendations": [
                    {
                        "AccountScope": "PAYER",
                        "TermInYears": "ONE_YEAR",
                        "PaymentOption": "NO_UPFRONT",
                        "LookbackPeriodInDays": "THIRTY_DAYS",
                        "RecommendationSummary": {"TotalEstimatedMonthlySavingsAmount": "99"},
                        "RecommendationDetails": [
                            {
                                "AccountId": "012345678901",
                                "InstanceDetails": {"EC2InstanceDetails": {"InstanceType": instance_type}},
                                "EstimatedMonthlySavingsAmount": monthly_savings,
                            },
                            {
                                "AccountId": "012345678901",
                                "InstanceDetails": {"EC2InstanceDetails": {"InstanceType": "c5.xlarge"}},
                                "EstimatedMonthlySavingsAmount": "1",
                            },
                        ],
                    }
                ],
            }

        empty: dict[str, Any] = {"Recommendations": []}
        batches, send = self._run(
            [recommendations("m5.large", "12.5"), empty, empty, empty],
            manager,
            endpoint="reservation_purchase_recommendations",
        )

        payloads = [call[0][3] for call in send.call_args_list]
        assert [payload["Service"] for payload in payloads] == list(RESERVATION_SERVICES)
        assert all("TimePeriod" not in payload and payload["TermInYears"] == "ONE_YEAR" for payload in payloads)

        rows = batches[0]
        assert [row["instance_details_ec2_instance_details_instance_type"] for row in rows] == ["m5.large", "c5.xlarge"]
        assert rows[0]["service"] == RESERVATION_SERVICES[0]
        assert rows[0]["account_id"] == "012345678901"
        assert rows[0]["payment_option"] == "NO_UPFRONT"
        assert rows[0]["estimated_monthly_savings_amount"] == "12.5"
        assert not any(column.startswith("recommendation_summary") for column in rows[0])
        assert rows[0]["recommendation_key"] != rows[1]["recommendation_key"]

        # New estimates for the same instance on the next sync must keep the same key.
        later, _ = self._run(
            [recommendations("m5.large", "40"), empty, empty, empty],
            FakeResumeManager(),
            endpoint="reservation_purchase_recommendations",
        )
        assert later[0][0]["recommendation_key"] == rows[0]["recommendation_key"]


def savings_plans_recommendation(offering_id: str, monthly_savings: str) -> dict[str, Any]:
    return {
        "Metadata": {"RecommendationId": "rec-1", "GenerationTimestamp": "2024-03-03T01:00:00Z"},
        "SavingsPlansPurchaseRecommendation": {
            "AccountScope": "PAYER",
            "SavingsPlansType": "COMPUTE_SP",
            "TermInYears": "ONE_YEAR",
            "PaymentOption": "NO_UPFRONT",
            "LookbackPeriodInDays": "THIRTY_DAYS",
            "SavingsPlansPurchaseRecommendationSummary": {"EstimatedMonthlySavingsAmount": "99"},
            "SavingsPlansPurchaseRecommendationDetails": [
                {
                    "SavingsPlansDetails": {"OfferingId": offering_id},
                    "AccountId": "012345678901",
                    "HourlyCommitmentToPurchase": "0.50",
                    "EstimatedROI": "25",
                    "EstimatedSPCost": "360",
                    "EstimatedMonthlySavingsAmount": monthly_savings,
                    "RecommendationDetailId": f"detail-{monthly_savings}",
                },
            ],
        },
        "NextPageToken": "page-2",
    }


def run_savings_plans_recommendations(
    monthly_savings: str = "12.5",
    resume_state: Optional[AwsCostExplorerResumeConfig] = None,
    now: str = "2024-03-03T12:00:00Z",
) -> DriveResult:
    second_page = {
        "SavingsPlansPurchaseRecommendation": {
            "SavingsPlansType": "COMPUTE_SP",
            "SavingsPlansPurchaseRecommendationDetails": [
                {"SavingsPlansDetails": {"OfferingId": "offering-b"}, "AccountId": "012345678901"}
            ],
        }
    }

    def respond(request: RecordedRequest) -> ScriptedResponse:
        payload = request.json()
        if payload["SavingsPlansType"] != "COMPUTE_SP":
            # A plan type with no recommendation comes back with an empty recommendation object.
            return ScriptedResponse(json={"Metadata": {}, "SavingsPlansPurchaseRecommendation": {}})
        if payload.get("NextPageToken") == "page-2":
            return ScriptedResponse(json=second_page)
        return ScriptedResponse(json=savings_plans_recommendation("offering-a", monthly_savings))

    config = AwsCostExplorerSourceConfig.from_dict(
        {"aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "secret"}
    )
    with time_machine.travel(now, tick=False):
        return SourceDriver(AwsCostExplorerSource(), config).run(
            "savings_plans_purchase_recommendations", respond, resume_state=resume_state
        )


def test_savings_plans_purchase_recommendations_yield_a_row_per_detail_per_plan_type() -> None:
    result = run_savings_plans_recommendations("12.5")

    assert result.raised is None
    requests_sent = [request.json() for request in result.requests]
    assert [(payload["SavingsPlansType"], payload.get("NextPageToken")) for payload in requests_sent] == [
        ("COMPUTE_SP", None),
        ("COMPUTE_SP", "page-2"),
        *[(plan_type, None) for plan_type in SAVINGS_PLANS_TYPES[1:]],
    ]

    rows = result.rows
    assert [row["savings_plans_details_offering_id"] for row in rows] == ["offering-a", "offering-b"]
    assert rows[0]["savings_plans_type"] == "COMPUTE_SP"
    assert rows[0]["account_id"] == "012345678901"
    assert rows[0]["hourly_commitment_to_purchase"] == "0.50"
    assert rows[0]["estimated_roi"] == "25"
    assert rows[0]["estimated_sp_cost"] == "360"
    assert rows[0]["recommendation_detail_id"] == "detail-12.5"
    assert rows[0]["metadata_recommendation_id"] == "rec-1"
    assert not any("summary" in column for column in rows[0])
    assert rows[0]["recommendation_key"] != rows[1]["recommendation_key"]

    # Each cursor names the next request, so a hand-off never reads a finished page or plan type again.
    assert result.committed_states == [
        AwsCostExplorerResumeConfig(window_start="2024-03-03", next_page_token="page-2", slice_key="COMPUTE_SP"),
        AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="EC2_INSTANCE_SP"),
        AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="SAGEMAKER_SP"),
        AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="DATABASE_SP"),
        AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="DATABASE_SP", completed=True),
    ]
    assert result.final_state is None

    later = run_savings_plans_recommendations("40")
    assert later.rows[0]["recommendation_key"] == rows[0]["recommendation_key"]


@pytest.mark.parametrize(
    "resume_state,now,expected_requests",
    [
        pytest.param(
            AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="SAGEMAKER_SP"),
            "2024-03-03T12:00:00Z",
            [("SAGEMAKER_SP", None), ("DATABASE_SP", None)],
            id="same_day",
        ),
        pytest.param(
            AwsCostExplorerResumeConfig(window_start="2024-03-03", next_page_token="page-2", slice_key="COMPUTE_SP"),
            "2024-03-04T00:10:00Z",
            [("COMPUTE_SP", "page-2"), *[(plan_type, None) for plan_type in SAVINGS_PLANS_TYPES[1:]]],
            id="after_midnight",
        ),
        pytest.param(
            AwsCostExplorerResumeConfig(window_start="2024-03-03", slice_key="DATABASE_SP", completed=True),
            "2024-03-03T12:00:00Z",
            [],
            id="completed",
        ),
    ],
)
def test_a_resumed_savings_plans_run_requests_only_what_is_left(
    resume_state: AwsCostExplorerResumeConfig, now: str, expected_requests: list[tuple[str, Optional[str]]]
) -> None:
    result = run_savings_plans_recommendations(resume_state=resume_state, now=now)

    assert result.raised is None
    assert [
        (request.json()["SavingsPlansType"], request.json().get("NextPageToken")) for request in result.requests
    ] == expected_requests
    assert result.final_state is None
