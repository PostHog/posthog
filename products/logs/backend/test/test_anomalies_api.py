import datetime as dt
from typing import get_args

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.models import OrganizationMembership

from products.access_control.backend.facade.testing import set_member_property_access
from products.apm.backend.facade.api import BaselineStage, Direction, IssueState, TrafficTier, VerdictType
from products.logs.backend.anomaly_scan import ScanBucket, ScanBudgetExceeded, ScanIssue, ScanResult, ScanSeries
from products.logs.backend.presentation.views.anomalies_api import (
    LogsAnomalyScanRequestSerializer,
    LogsSeriesBandsRequestSerializer,
    LogsSeriesBandVerdict,
)
from products.logs.backend.series_bands import (
    BandBucket,
    BandSeries,
    BandVerdict,
    SeriesBandsFetchTruncated,
    SeriesBandsResult,
)

UTC = dt.UTC
T0 = dt.datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _scan_result(**overrides) -> ScanResult:
    defaults: dict = {
        "service_name": "svc",
        "eval_start": T0,
        "eval_end": T0 + dt.timedelta(hours=1),
        "lookback_buckets": 6 * 7 * 288,
        "eval_clipped": False,
        "degraded": False,
        "binding_constraints": [],
        "series": [
            ScanSeries(
                severity="info",
                stage=BaselineStage.MATURE,
                tier=TrafficTier.B,
                history_start=T0 - dt.timedelta(days=42),
                limited_by=None,
                buckets=[
                    ScanBucket(
                        time=T0,
                        observed=120.0,
                        expected=100.0,
                        lower=60.0,
                        upper=150.0,
                        stage=BaselineStage.MATURE,
                        verdict=None,
                    )
                ],
            )
        ],
        "issues": [
            ScanIssue(
                direction=Direction.UP,
                severity="info",
                kind=VerdictType.SPIKE,
                state=IssueState.ACTIVE,
                opened_at=T0 + dt.timedelta(minutes=10),
                last_anomalous_at=T0 + dt.timedelta(minutes=30),
                resolved_at=None,
                anomalous_bucket_times=[T0 + dt.timedelta(minutes=10)],
            )
        ],
    }
    defaults.update(overrides)
    return ScanResult(**defaults)


def _bands_result(**overrides) -> SeriesBandsResult:
    defaults: dict = {
        "service_name": "svc",
        "window_start": T0 - dt.timedelta(days=7),
        "window_end": T0,
        "interval_minutes": 60,
        "series_truncated": False,
        "series": [
            BandSeries(
                namespace="ns",
                environment="prod",
                severity="error",
                total_count=25,
                baseline_weeks=5,
                history_start=T0 - dt.timedelta(weeks=5),
                band_ready_at=None,
                interval_minutes=60,
                coarsened_reason="sparse",
                buckets=[BandBucket(time=T0 - dt.timedelta(hours=1), observed=25, lower=9.0, upper=57.0)],
            )
        ],
    }
    defaults.update(overrides)
    return SeriesBandsResult(**defaults)


class TestScanRequestValidation(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "missing_service",
                {"dateRange": {"date_from": "2026-06-01T00:00:00Z", "date_to": "2026-06-02T00:00:00Z"}},
            ),
            ("missing_window", {"serviceName": "svc"}),
            (
                "inverted_window",
                {
                    "serviceName": "svc",
                    "dateRange": {"date_from": "2026-06-02T00:00:00Z", "date_to": "2026-06-01T00:00:00Z"},
                },
            ),
            (
                "window_over_seven_days",
                {
                    "serviceName": "svc",
                    "dateRange": {"date_from": "2026-06-01T00:00:00Z", "date_to": "2026-06-09T00:00:00Z"},
                },
            ),
        ]
    )
    def test_invalid_payloads(self, _name: str, payload: dict) -> None:
        serializer = LogsAnomalyScanRequestSerializer(data=payload)
        assert not serializer.is_valid()

    def test_valid_payload(self) -> None:
        serializer = LogsAnomalyScanRequestSerializer(
            data={
                "serviceName": "svc",
                "dateRange": {"date_from": "2026-06-01T00:00:00Z", "date_to": "2026-06-02T00:00:00Z"},
            }
        )
        assert serializer.is_valid(), serializer.errors


class TestLogsAnomalyScanAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.url = f"/api/projects/{self.team.pk}/logs/anomalies/scan/"
        self._ff_patcher = patch("posthoganalytics.feature_enabled", return_value=True)
        self._ff_patcher.start()
        self.addCleanup(self._ff_patcher.stop)

    def _payload(self) -> dict:
        return {
            "serviceName": "svc",
            "dateRange": {"date_from": "2026-06-01T12:00:00Z", "date_to": "2026-06-01T13:00:00Z"},
        }

    def test_flag_off_is_forbidden(self):
        self._ff_patcher.stop()
        with patch("posthoganalytics.feature_enabled", return_value=False):
            response = self.client.post(self.url, self._payload(), format="json")
        self._ff_patcher.start()
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_invalid_body_is_rejected_before_scanning(self):
        with patch("products.logs.backend.presentation.views.anomalies_api.run_scan") as run:
            response = self.client.post(self.url, {"serviceName": "svc"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        run.assert_not_called()

    def test_scan_response_shape(self):
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_scan", return_value=_scan_result()
        ) as run:
            response = self.client.post(self.url, self._payload(), format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        run.assert_called_once()
        data = response.json()
        assert data["service_name"] == "svc"
        assert data["binding_constraints"] == []
        assert data["lookback_days"] == 42.0
        series = data["series"][0]
        assert series["severity"] == "info"
        assert series["buckets"][0]["observed"] == 120.0
        assert series["buckets"][0]["verdict"] is None
        issue = data["issues"][0]
        assert issue["direction"] == "up"
        assert issue["state"] == "active"
        assert issue["resolved_at"] is None

    @parameterized.expand([("same_access", False, 1), ("restricted_since", True, 2)])
    def test_repeat_scan_is_served_from_cache_only_to_members_with_the_same_access(
        self, _name: str, restricted_on_repeat: bool, scans: int
    ):
        set_member_property_access(team=self.team, membership=self.organization_membership, access="admin")
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_scan", return_value=_scan_result()
        ) as run:
            first = self.client.post(self.url, self._payload(), format="json")
            if restricted_on_repeat:
                self.organization_membership.level = OrganizationMembership.Level.MEMBER
                self.organization_membership.save()
            second = self.client.post(self.url, self._payload(), format="json")

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        assert run.call_count == scans

    def test_budget_exhaustion_returns_422(self):
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_scan",
            side_effect=ScanBudgetExceeded("over budget"),
        ):
            response = self.client.post(self.url, self._payload(), format="json")
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


class TestSeriesBandsRequestValidation(SimpleTestCase):
    @parameterized.expand([(5, True), (15, True), (30, True), (60, True), (None, True), (7, False), (120, False)])
    def test_interval_must_sit_on_the_ladder_or_be_null(self, interval_minutes: int | None, valid: bool) -> None:
        serializer = LogsSeriesBandsRequestSerializer(data={"serviceName": "svc", "intervalMinutes": interval_minutes})
        assert serializer.is_valid() is valid, serializer.errors
        if valid:
            assert serializer.validated_data["intervalMinutes"] == interval_minutes

    def test_interval_may_be_omitted(self) -> None:
        serializer = LogsSeriesBandsRequestSerializer(data={"serviceName": "svc"})
        assert serializer.is_valid(), serializer.errors
        assert "intervalMinutes" not in serializer.validated_data

    def test_verdict_choices_match_the_domain_verdicts(self) -> None:
        # ChoiceField does not validate on output, so a domain verdict the choices
        # miss would ship in the payload against an OpenAPI enum that omits it.
        assert set(LogsSeriesBandVerdict.values) == set(get_args(BandVerdict))


class TestLogsSeriesBandsAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.url = f"/api/projects/{self.team.pk}/logs/anomalies/series_bands/"
        self._ff_patcher = patch("posthoganalytics.feature_enabled", return_value=True)
        self._ff_patcher.start()
        self.addCleanup(self._ff_patcher.stop)

    @parameterized.expand([("same_access", False, 1), ("restricted_since", True, 2)])
    def test_repeat_request_is_served_from_cache_only_to_members_with_the_same_access(
        self, _name: str, restricted_on_repeat: bool, fetches: int
    ):
        set_member_property_access(team=self.team, membership=self.organization_membership, access="admin")
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_series_bands", return_value=_bands_result()
        ) as run:
            first = self.client.post(self.url, {"serviceName": "svc"}, format="json")
            if restricted_on_repeat:
                self.organization_membership.level = OrganizationMembership.Level.MEMBER
                self.organization_membership.save()
            second = self.client.post(self.url, {"serviceName": "svc"}, format="json")

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.status_code == status.HTTP_200_OK, second.json()
        assert run.call_count == fetches

    def test_invalid_body_is_rejected_before_querying(self):
        with patch("products.logs.backend.presentation.views.anomalies_api.run_series_bands") as run:
            response = self.client.post(self.url, {}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        run.assert_not_called()

    def test_response_shape(self):
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_series_bands", return_value=_bands_result()
        ) as run:
            response = self.client.post(self.url, {"serviceName": "svc"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        kwargs = run.call_args.kwargs
        assert run.call_args.args == (self.team, "svc")
        assert kwargs["interval_minutes"] == 60
        assert kwargs["window_end"] - kwargs["window_start"] == dt.timedelta(days=7)
        data = response.json()
        assert data["service_name"] == "svc"
        assert data["interval_minutes"] == 60
        assert data["series_truncated"] is False
        series = data["series"][0]
        assert (series["namespace"], series["environment"], series["severity"]) == ("ns", "prod", "error")
        assert series["baseline_weeks"] == 5
        assert series["history_start"] == (T0 - dt.timedelta(weeks=5)).isoformat().replace("+00:00", "Z")
        assert series["band_ready_at"] is None
        assert series["interval_minutes"] == 60
        assert series["coarsened_reason"] == "sparse"
        assert series["buckets"][0] == {
            "time": (T0 - dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "observed": 25,
            "lower": 9.0,
            "upper": 57.0,
            "verdict": None,
        }

    @parameterized.expand([("-7d", 60), ("-1d", 15)])
    def test_omitted_interval_is_picked_from_the_window(self, date_from: str, expected_interval: int):
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_series_bands",
            return_value=_bands_result(interval_minutes=expected_interval),
        ) as run:
            response = self.client.post(
                self.url, {"serviceName": "svc", "dateRange": {"date_from": date_from}}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert run.call_args.kwargs["interval_minutes"] == expected_interval
        assert response.json()["interval_minutes"] == expected_interval

    @parameterized.expand(
        [
            ("span_over_seven_days", {"dateRange": {"date_from": "-14d"}}, "at most 7 days"),
            (
                "start_beyond_retention",
                {"dateRange": {"date_from": "-40d", "date_to": "-34d"}},
                "at most 35 days ago",
            ),
            (
                "over_bucket_cap",
                {"dateRange": {"date_from": "-7d"}, "intervalMinutes": 5},
                "over the cap of 500 buckets per series. Use a 30 minute grain",
            ),
        ]
    )
    def test_unusable_window_is_rejected_before_querying(self, _name: str, body: dict, expected: str):
        with patch("products.logs.backend.presentation.views.anomalies_api.run_series_bands") as run:
            response = self.client.post(self.url, {"serviceName": "svc", **body}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert expected in response.json()["error"]
        run.assert_not_called()

    def test_truncated_fetch_returns_422(self):
        with patch(
            "products.logs.backend.presentation.views.anomalies_api.run_series_bands",
            side_effect=SeriesBandsFetchTruncated("too many rows"),
        ):
            response = self.client.post(self.url, {"serviceName": "svc"}, format="json")
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
