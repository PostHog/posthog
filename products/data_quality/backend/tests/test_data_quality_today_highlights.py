from datetime import date
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache

from parameterized import parameterized

from posthog.constants import AvailableFeature

from products.access_control.backend.facade.testing import create_access_control
from products.data_catalog.backend.facade.api import upsert_metric
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.facade.enums import CheckRunStatus, CheckSeverity, CheckType, SubjectType
from products.data_quality.backend.facade.today_highlights import HIGHLIGHT_SOURCES
from products.data_quality.backend.models import DataQualityCheck
from products.today.backend.facade.testing import highlight_context

FAILING_URL = "/models?tab=data-quality&status=failing"


class TestDataQualityTodayHighlights(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.orders = self._view("orders")
        self.refunds = self._view("refunds")

    def _view(self, name: str) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team, name=name, query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )

    def _check(self, view: DataWarehouseSavedQuery, **kwargs) -> DataQualityCheck:
        defaults = {
            "team": self.team,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": view.id,
            "subject_name": view.name,
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            "fingerprint": uuid4().hex,
            "last_status": CheckRunStatus.FAILED,
        }
        return DataQualityCheck.objects.for_team(self.team.id).create(**{**defaults, **kwargs})

    def _metric_check(self, name: str) -> DataQualityCheck:
        metric = upsert_metric(
            team=self.team,
            user=self.user,
            name=name,
            description=name,
            definition={"kind": "HogQLQuery", "query": "SELECT 1 AS value"},
        )
        return self._check(
            self.orders,
            subject_type=SubjectType.METRIC,
            saved_query_id=None,
            metric_id=metric.id,
            subject_name=metric.name,
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT * FROM {metric} WHERE value < 1"},
            severity=CheckSeverity.ERROR,
        )

    def _deny_warehouse(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        create_access_control(team_id=self.team.id, resource="warehouse_objects", access_level="none")
        cache.clear()

    def _find(self) -> list[tuple[str, str, str, str | None, float]]:
        source = next(s for s in HIGHLIGHT_SOURCES if s.name == "data_quality_failing_checks")
        found = source.find(highlight_context(team=self.team, user=self.user, today=date(2026, 11, 30)))
        return [(c.key, c.title, c.detail, c.url, c.importance) for c in found.items]

    def _deny_view(self, view: DataWarehouseSavedQuery) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        create_access_control(
            team_id=self.team.id,
            resource="warehouse_view",
            resource_id=str(view.id),
            organization_member_id=self.organization_membership.id,
            access_level="none",
        )
        warehouse_ac = patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
        )
        warehouse_ac.start()
        self.addCleanup(warehouse_ac.stop)
        cache.clear()

    @parameterized.expand(
        [
            (
                "errors_and_warnings",
                [
                    ("orders", CheckSeverity.ERROR, "customer_id"),
                    ("orders", CheckSeverity.WARN, "amount"),
                    ("refunds", CheckSeverity.WARN, "customer_id"),
                ],
                "Data quality check on ‘orders’ is failing",
                "2 more have warnings. Review them in Data quality",
                0.7,
            ),
            (
                "errors_and_one_warning",
                [
                    ("orders", CheckSeverity.ERROR, "customer_id"),
                    ("refunds", CheckSeverity.ERROR, "customer_id"),
                    ("refunds", CheckSeverity.WARN, "amount"),
                ],
                "2 data quality checks are failing",
                "1 more has a warning. Review them in Data quality",
                0.7,
            ),
            (
                "warnings_only",
                [("orders", CheckSeverity.WARN, "customer_id"), ("refunds", CheckSeverity.WARN, "customer_id")],
                "2 data quality checks have warnings",
                "Review them in Data quality",
                0.35,
            ),
        ]
    )
    def test_failing_checks_make_one_row_ranked_by_their_worst_severity(
        self,
        _name: str,
        failing: list[tuple[str, CheckSeverity, str]],
        title: str,
        detail: str,
        importance: float,
    ) -> None:
        for view_name, severity, column in failing:
            self._check(getattr(self, view_name), severity=severity, column_name=column)
        self._check(self.refunds, severity=CheckSeverity.ERROR, column_name="passed", last_status=CheckRunStatus.PASSED)
        self._check(self.refunds, severity=CheckSeverity.ERROR, column_name="disabled", enabled=False)
        self._check(self.refunds, severity=CheckSeverity.ERROR, column_name="deleted", deleted=True)

        self.assertEqual(self._find(), [("data_quality_failing", title, detail, FAILING_URL, importance)])

    def test_checks_on_a_view_the_viewer_cannot_read_are_not_counted(self) -> None:
        self._check(self.orders, severity=CheckSeverity.ERROR)
        self._deny_view(self.orders)

        self.assertEqual(self._find(), [])

    @parameterized.expand(
        [
            (
                "one_metric",
                ["revenue"],
                "Data quality check on ‘revenue’ is failing",
                "Review it in Data quality",
                "/data-catalog/metrics/revenue?tab=data-quality",
            ),
            (
                "several_metrics",
                ["revenue", "signups"],
                "2 data quality checks are failing",
                "Review them in the data catalog",
                "/data-catalog?tab=metrics",
            ),
        ]
    )
    def test_a_viewer_without_warehouse_access_is_sent_to_the_metrics_they_can_open(
        self, _name: str, metric_names: list[str], title: str, detail: str, url: str
    ) -> None:
        self._check(self.orders, severity=CheckSeverity.ERROR)
        for name in metric_names:
            self._metric_check(name)
        self._deny_warehouse()

        self.assertEqual(self._find(), [("data_quality_failing", title, detail, url, 0.7)])
