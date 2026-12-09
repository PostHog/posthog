"""Billing reads for one project: its usage, its share of the organization's spend and its forecast.

The usage and spend reads are the organization reads pinned to the project's teams, so a project's
numbers match what the organization routes report for it. The forecast is billing's project forecast.

Features, the products summary and usage status belong to the organization and are the same for
every project in it. The project routes return them as the organization routes do.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from django.http import StreamingHttpResponse

import requests
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import permissions, serializers
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.auth import ProjectSecretAPIKeyAuthentication
from posthog.models import Organization, Team
from posthog.rate_limit import BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle

from ee.api.billing import BillingExportThrottle, BillingQueryTimeout, BillingUsageRequestSerializer
from ee.api.organization_billing import (
    BillingFeaturesSerializer,
    BillingPeriodSerializer,
    BillingProductsSummarySerializer,
    BillingReadViewSet,
    CatalogKind,
    PaginatedBillingSpendTimeSeriesListSerializer,
    PaginatedBillingTimeSeriesPointListSerializer,
    ProjectBillingUsageStatusSerializer,
    _billing_period,
    _iso,
    _usage_status,
)
from ee.billing.grants import BillingEntitlement

PROJECT_BREAKDOWNS_MESSAGE = 'Pass `["type"]` for a series per product, or omit breakdowns for one series.'


def _stored_billing_period(organization: Organization) -> Optional[dict[str, Any]]:
    """The billing period PostHog stores on the organization, in the shape billing returns it. None when
    PostHog stores no period, or when its period ended and PostHog does not store the next one yet."""
    period = organization.current_billing_period
    if period is None:
        return None
    start, end = int(period.start.timestamp()), int(period.end.timestamp())
    if end <= datetime.now(UTC).timestamp():
        return None
    return {
        "current_period_start": start,
        "current_period_end": end,
        # Billing calls a period longer than 31 days a year.
        "interval": "year" if end - start > timedelta(days=31).total_seconds() else "month",
    }


class ProjectTimeseriesRequestSerializer(BillingUsageRequestSerializer):
    """One project's series: the organization series' parameters without the project filter, the
    project fold and paging, because the route already names the project."""

    team_ids = None  # type: ignore[assignment]
    top_projects = None  # type: ignore[assignment]
    page_size = None  # type: ignore[assignment]
    after = None  # type: ignore[assignment]
    breakdowns = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=(
            'JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `["type"]` '
            "for a series per product."
        ),
    )

    def validate_breakdowns(self, value: Optional[str]) -> Optional[str]:
        value = super().validate_breakdowns(value)
        if value and json.loads(value) not in ([], ["type"]):
            raise serializers.ValidationError(PROJECT_BREAKDOWNS_MESSAGE)
        return value


class ProjectUsageItemSerializer(serializers.Serializer):
    usage_key = serializers.CharField(help_text="The usage counter, as the usage series names it.")
    name = serializers.CharField(help_text="The counter's display name.")
    usage = serializers.FloatField(help_text="The project's usage of the counter so far this billing period.")


class ProjectUsageSummarySerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(
        allow_null=True,
        help_text=(
            "The billing period the usage covers. An organization without a subscription has a rolling 30-day "
            "period. Null when billing returns no period, and the usage then covers the current calendar month in UTC."
        ),
    )
    results = ProjectUsageItemSerializer(many=True, help_text="One entry per usage counter the project reported.")


class ProjectSpendItemSerializer(serializers.Serializer):
    usage_key = serializers.CharField(help_text="The usage counter, as the spend series names it.")
    name = serializers.CharField(help_text="The counter's display name.")
    current_amount_usd = serializers.CharField(
        help_text="The project's share of the organization's spend on the counter so far this billing period."
    )


class ProjectSpendSummarySerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(
        allow_null=True,
        help_text=(
            "The billing period the spend covers. An organization without a subscription has a rolling 30-day "
            "period. Null when billing returns no period, and the spend then covers the current calendar month in UTC."
        ),
    )
    current_total_amount_usd = serializers.CharField(help_text="The sum of the amounts in `results`.")
    results = ProjectSpendItemSerializer(many=True, help_text="One entry per usage counter the project has spend on.")


class ProjectForecastItemSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    projected_usage = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "The project's projected usage for the whole billing period, from the trend of its own daily usage. "
            "Null for an item with no usage price."
        ),
    )
    projected_amount_usd = serializers.CharField(
        allow_null=True,
        help_text=(
            "The project's share of the organization's projected amount for the item, split by projected usage. "
            "Null for an item with no usage price."
        ),
    )
    projected_to_exceed_limit = serializers.BooleanField(
        help_text=(
            "True when the organization's projected usage of the item passes its limit before the period ends. "
            "The limit belongs to the organization, so the value is the same for every project in it."
        )
    )


class ProjectProductForecastSerializer(ProjectForecastItemSerializer):
    addons = ProjectForecastItemSerializer(many=True)


class ProjectForecastSerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    projected_total_amount_usd = serializers.CharField(help_text="The sum of the project's projected amounts.")
    products = ProjectProductForecastSerializer(many=True)
    computed_at = serializers.DateTimeField()


PROJECT_BILLING_READ_ACTIONS = [
    "usage",
    "spend",
    "forecast",
    "usage_timeseries",
    "spend_timeseries",
    "usage_export",
    "spend_export",
]
# The organization's own reads, the same for every project in it, and readable by any member.
ORGANIZATION_READ_ACTIONS = ["features", "products_summary", "usage_status"]
EXPORT_THROTTLES = [BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle, BillingExportThrottle]


@extend_schema(extensions={"x-product": "billing"})
class ProjectBillingViewSet(BillingReadViewSet):
    """Read one project's usage and its share of the organization's spend, and its organization's
    features, products and usage status.

    A credential reaches a project when it covers the project. An organization-wide session, personal
    key or OAuth token covers every project. A project-scoped key covers its projects, and a project
    secret key with `billing:read` covers its own project.
    """

    authentication_classes = [ProjectSecretAPIKeyAuthentication]
    psak_allowed_actions = PROJECT_BILLING_READ_ACTIONS + ORGANIZATION_READ_ACTIONS
    scope_object_read_actions = PROJECT_BILLING_READ_ACTIONS + ORGANIZATION_READ_ACTIONS
    # The routing mixin adds the project membership check for project routes.
    permission_classes = [permissions.IsAuthenticated]

    def _project_team_ids(self) -> list[int]:
        """Every team in the project. Billing reports usage per team, and a project's environments are
        its teams."""
        return sorted(
            Team.objects.filter(project_id=self.team.project_id, organization_id=self.organization.id).values_list(
                "id", flat=True
            )
        )

    def _period_series(self, request: Request, kind: str) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
        """The billing period and the project's usage or spend series per usage counter since the period
        began."""
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.USAGE_READ)
        manager = self._manager()
        # The period PostHog stores costs billing nothing. When PostHog stores no period, or its period ended,
        # billing's project status supplies the period, because billing renews a period once it ends.
        billing_period = _stored_billing_period(organization)
        if billing_period is None:
            try:
                billing_period = manager.get_project_usage_status(organization, grants).get("billing_period")
            except requests.Timeout:
                raise BillingQueryTimeout()
        period = _billing_period(billing_period)
        today = datetime.now(UTC).date()
        period_start = (period or {}).get("current_period_start")
        start_date = period_start[:10] if period_start else today.replace(day=1).isoformat()
        params: dict[str, Any] = {
            "start_date": start_date,
            "end_date": today.isoformat(),
            "breakdowns": json.dumps(["type"]),
            "team_ids": json.dumps(self._project_team_ids()),
        }
        self._scope_projects(request, grants, organization, params)
        try:
            data = manager.get_organization_timeseries(organization, grants, kind, params)
        except requests.Timeout:
            raise BillingQueryTimeout()
        return period, data.get("results", [])

    @extend_schema(
        operation_id="billing_project_usage_retrieve",
        summary="Get a project's usage so far this billing period",
        responses={200: OpenApiResponse(response=ProjectUsageSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage")
    def usage(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        period, series_list = self._period_series(request, "usage")
        results = [
            {
                "usage_key": _usage_key(series.get("breakdown_value")),
                "name": series.get("label") or "",
                "usage": float(sum(value or 0 for value in series.get("data") or [])),
            }
            for series in series_list
        ]
        return Response({"billing_period": period, "results": results})

    @extend_schema(
        operation_id="billing_project_spend_retrieve",
        summary="Get a project's share of spend so far this billing period",
        responses={200: OpenApiResponse(response=ProjectSpendSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="spend")
    def spend(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        period, series_list = self._period_series(request, "spend")
        amounts = [
            (series, sum((Decimal(str(value or 0)) for value in series.get("data") or []), Decimal(0)))
            for series in series_list
        ]
        return Response(
            {
                "billing_period": period,
                "current_total_amount_usd": _usd(sum((amount for _, amount in amounts), Decimal(0))),
                "results": [
                    {
                        "usage_key": _usage_key(series.get("breakdown_value")),
                        "name": series.get("label") or "",
                        "current_amount_usd": _usd(amount),
                    }
                    for series, amount in amounts
                ],
            }
        )

    @extend_schema(
        operation_id="billing_project_forecast_retrieve",
        summary="Get a project's forecast for the rest of the billing period",
        responses={200: OpenApiResponse(response=ProjectForecastSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="forecast")
    def forecast(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.USAGE_READ)
        params: dict[str, Any] = {"team_ids": json.dumps(self._project_team_ids())}
        self._scope_projects(request, grants, organization, params)
        try:
            data = self._manager().get_project_forecast(organization, grants, json.loads(params["team_ids"]))
        except requests.Timeout:
            raise BillingQueryTimeout()
        return Response(
            {
                **data,
                "billing_period": _billing_period(data.get("billing_period")),
                "computed_at": _iso(data.get("computed_at")),
            }
        )

    @extend_schema(
        operation_id="billing_project_usage_timeseries_retrieve",
        summary="A project's usage over time",
        parameters=[ProjectTimeseriesRequestSerializer],
        responses={200: OpenApiResponse(response=PaginatedBillingTimeSeriesPointListSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage/timeseries")
    def usage_timeseries(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._timeseries(
            request, "usage", ProjectTimeseriesRequestSerializer, pinned_team_ids=self._project_team_ids()
        )

    @extend_schema(
        operation_id="billing_project_spend_timeseries_retrieve",
        summary="A project's share of spend over time",
        parameters=[ProjectTimeseriesRequestSerializer],
        responses={200: OpenApiResponse(response=PaginatedBillingSpendTimeSeriesListSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="spend/timeseries")
    def spend_timeseries(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._timeseries(
            request, "spend", ProjectTimeseriesRequestSerializer, pinned_team_ids=self._project_team_ids()
        )

    @extend_schema(
        operation_id="billing_project_usage_export_download",
        summary="Export a project's usage as CSV",
        parameters=[ProjectTimeseriesRequestSerializer],
        responses={(200, "text/csv"): OpenApiResponse(response=bytes)},
    )
    @action(methods=["GET"], detail=False, url_path="usage/export", throttle_classes=EXPORT_THROTTLES)
    def usage_export(self, request: Request, *args: Any, **kwargs: Any) -> StreamingHttpResponse:
        return self._export(
            request, "usage", ProjectTimeseriesRequestSerializer, pinned_team_ids=self._project_team_ids()
        )

    @extend_schema(
        operation_id="billing_project_spend_export_download",
        summary="Export a project's share of spend as CSV",
        parameters=[ProjectTimeseriesRequestSerializer],
        responses={(200, "text/csv"): OpenApiResponse(response=bytes)},
    )
    @action(methods=["GET"], detail=False, url_path="spend/export", throttle_classes=EXPORT_THROTTLES)
    def spend_export(self, request: Request, *args: Any, **kwargs: Any) -> StreamingHttpResponse:
        return self._export(
            request, "spend", ProjectTimeseriesRequestSerializer, pinned_team_ids=self._project_team_ids()
        )

    @extend_schema(
        operation_id="billing_project_features_retrieve",
        summary="Get the features the project's organization has",
        responses={200: OpenApiResponse(response=BillingFeaturesSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="features")
    def features(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._features(request)

    @extend_schema(
        operation_id="billing_project_products_summary_retrieve",
        summary="Get every product in summary for the project's organization",
        responses={200: OpenApiResponse(response=BillingProductsSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="products/summary")
    def products_summary(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._products_summary(request)

    @extend_schema(
        operation_id="billing_project_usage_status_retrieve",
        summary="Get whether the project's organization is over or near its limits, without the counts or limits",
        responses={200: OpenApiResponse(response=ProjectBillingUsageStatusSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage/status")
    def usage_status(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        return Response(_usage_status(organization, self._manager().get_project_usage_status(organization, grants)))


def _usd(amount: Decimal) -> str:
    return f"{amount:.2f}"


def _usage_key(breakdown_value: Any) -> str:
    """The product dimension of a series broken down by type. Billing sends it alone or as the first
    of the breakdown's values."""
    if isinstance(breakdown_value, list):
        return str(breakdown_value[0]) if breakdown_value else ""
    return str(breakdown_value or "")
