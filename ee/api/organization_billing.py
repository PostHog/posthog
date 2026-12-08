"""The organization billing API: /api/organizations/{organization_id}/billing/.

Each action reads one resource from billing's /api/v2/billing/ routes with the access token
PostHog mints for the caller (ee.billing.access_token) and reshapes billing's payload into the
organization API contract: bare objects, ISO 8601 timestamps, its own field names. PostHog decides what
the caller may read (ee.billing.grants); billing checks the token and returns the data.
"""

from __future__ import annotations

import json
import dataclasses
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Optional, cast

from django.conf import settings
from django.db import models
from django.http import StreamingHttpResponse
from django.utils.cache import patch_vary_headers

import requests
from asgiref.sync import sync_to_async
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_field
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, Throttled
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import streaming_response
from posthog.billing.self_build_cost import (
    DEFINITIONS as SELF_BUILD_COST_DEFINITIONS,
    Estimate,
    EstimateRequest,
    estimate,
    org_billing_from_payloads,
)
from posthog.cloud_utils import get_cached_instance_license
from posthog.event_usage import report_user_action, sanitize_header_value
from posthog.models import Organization, OrganizationIntegration, Team, User
from posthog.permissions import OrganizationMemberPermissions
from posthog.rate_limit import BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle
from posthog.utils import get_trusted_client_ip

from ee.api.billing import (
    BILLING_MANAGED_BY_PARTNER_HELP_TEXT,
    USAGE_BREAKDOWNS_MESSAGE,
    BillingExportThrottle,
    BillingManagedByPartnerSerializer,
    BillingQueryTimeout,
    BillingTimeSeriesPointSerializer,
    BillingUsageRequestSerializer,
    billing_managed_by_partner,
)
from ee.billing.billing_manager import BillingManager
from ee.billing.exports import (
    _gzip_stream,
    _release_export_stream_slot,
    _released_after,
    _resolve_team_labels,
    _rewrite_csv_labels,
    _stream_chunks,
    _take_export_stream_slot,
    exportable_team_ids,
)
from ee.billing.grants import BillingEntitlement, EffectiveBillingGrants, effective_billing_grants, visible_team_ids

BILLING_ACCESS_DENIED = "You do not have access to Billing for this organization."


class CatalogKind(models.TextChoices):
    """Discriminates products from add-ons wherever the two can appear together."""

    PRODUCT = "product"
    ADDON = "addon"


ORGANIZATION_BILLING_PROVIDER = {"posthog": "stripe", "vercel": "vercel"}


def _with_todays_usage(products: list[dict[str, Any]], organization_usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Product and add-on rows with today's usage added to the count and the ratio, as the root
    billing read does. Billing's figures stop at the last report; PostHog holds today's."""

    def add(item: dict[str, Any]) -> dict[str, Any]:
        own = organization_usage.get(item.get("usage_key") or "")
        todays = own.get("todays_usage") if isinstance(own, dict) else None
        if not todays:
            return item
        current = int(item.get("current_usage") or 0) + int(todays)
        limit = item.get("usage_limit")
        return {**item, "current_usage": current, "usage_ratio": current / limit if limit else 0}

    return [{**add(product), "addons": [add(addon) for addon in product.get("addons", [])]} for product in products]


def fetch_invoice_document(url: str) -> requests.Response:
    """Open the provider's PDF for streaming. Its own function so tests can stub it apart from the
    calls to billing."""
    return requests.get(url, stream=True, timeout=(5, 60))


async def document_chunks(upstream: requests.Response) -> AsyncIterator[bytes]:
    """The document as it arrives from the provider, one chunk at a time.

    Under ASGI, Django reads a synchronous iterator to its end before it sends the first byte, so
    the whole document would sit in memory. An asynchronous iterator goes out chunk by chunk. Each
    read blocks on the provider, so it runs in a worker thread.
    """
    chunks = upstream.iter_content(chunk_size=64 * 1024)
    read_chunk = sync_to_async(lambda: next(chunks, None), thread_sensitive=False)
    try:
        while (chunk := await read_chunk()) is not None:
            yield chunk
    finally:
        upstream.close()


def _iso(timestamp: Optional[int]) -> Optional[str]:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")


def _billing_period(period: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not period:
        return None
    return {
        "current_period_start": _iso(period.get("current_period_start")),
        "current_period_end": _iso(period.get("current_period_end")),
        "interval": period.get("interval"),
    }


def _usage_status(organization: Organization, data: dict[str, Any]) -> dict[str, Any]:
    """Usage as any member may see it. Per product and add-on: whether usage is over or approaching
    the limit, and whether PostHog limits the resource now. Billing's status carries the first two,
    and the organization's own usage record carries the quota dates. Each item keeps the fields
    billing sent, so the organization route keeps the limit and the project routes do not. The
    counts themselves are on `usage` and need usage read access."""
    organization_usage = organization.usage or {}

    def with_quota_state(item: dict[str, Any]) -> dict[str, Any]:
        own = organization_usage.get(item.get("usage_key") or "")
        own = own if isinstance(own, dict) else {}
        return {
            **item,
            "quota_limited_until": _iso(own.get("quota_limited_until")),
            "quota_limiting_suspended_until": _iso(own.get("quota_limiting_suspended_until")),
        }

    return {
        "billing_period": _billing_period(data.get("billing_period")),
        "usage_reported_through": data.get("usage_reported_through"),
        "products": [
            {**with_quota_state(product), "addons": [with_quota_state(a) for a in product.get("addons", [])]}
            for product in data.get("products", [])
        ],
    }


# Serializers describe the organization API's shapes for the generated schema. The actions build plain dicts.


class BillingPeriodSerializer(serializers.Serializer):
    current_period_start = serializers.DateTimeField()
    current_period_end = serializers.DateTimeField()
    interval = serializers.ChoiceField(choices=["month", "year"])


class TrialSerializer(serializers.Serializer):
    type = serializers.CharField()
    status = serializers.CharField()
    target = serializers.CharField()
    expires_at = serializers.DateTimeField(allow_null=True)


class LicenseSerializer(serializers.Serializer):
    plan = serializers.CharField()


class BillingSubscriptionSerializer(serializers.Serializer):
    customer_id = serializers.CharField(allow_null=True)
    has_active_subscription = serializers.BooleanField()
    subscription_level = serializers.CharField(allow_null=True)
    billing_plan = serializers.CharField(allow_null=True)
    billing_provider = serializers.ChoiceField(choices=["stripe", "vercel"], allow_null=True)
    is_annual_plan_customer = serializers.BooleanField()
    billing_period = BillingPeriodSerializer(allow_null=True)
    trial = TrialSerializer(allow_null=True)
    free_trial_until = serializers.DateTimeField(allow_null=True)
    discount_percent = serializers.IntegerField(allow_null=True)
    discount_amount_usd = serializers.CharField(allow_null=True)
    amount_off_expires_at = serializers.DateTimeField(allow_null=True)
    startup_program_label = serializers.CharField(allow_null=True)
    startup_program_label_previous = serializers.CharField(allow_null=True)
    billing_portal_url = serializers.URLField()
    invoices_url = serializers.URLField(required=False)
    license = LicenseSerializer()
    billing_managed_by_partner = BillingManagedByPartnerSerializer(
        allow_null=True, help_text=BILLING_MANAGED_BY_PARTNER_HELP_TEXT
    )


class ProductFeatureSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    unit = serializers.CharField(allow_null=True, required=False)
    limit = serializers.IntegerField(allow_null=True, required=False)
    note = serializers.CharField(allow_null=True, required=False)
    is_plan_default = serializers.BooleanField(required=False)
    entitlement_only = serializers.BooleanField(allow_null=True, required=False)
    category = serializers.CharField(allow_null=True, required=False)


class BillingFeaturesSerializer(serializers.Serializer):
    available_product_features = ProductFeatureSerializer(many=True)


class PriceTierSerializer(serializers.Serializer):
    flat_amount_usd = serializers.CharField()
    unit_amount_usd = serializers.CharField()
    up_to = serializers.IntegerField(allow_null=True)


class ProductBaseFeatureSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    images = serializers.JSONField(allow_null=True, required=False)
    icon_key = serializers.CharField(allow_null=True, required=False)
    type = serializers.CharField(allow_null=True, required=False)
    category = serializers.CharField(allow_null=True, required=False)


class ProductTrialConfigSerializer(serializers.Serializer):
    length = serializers.IntegerField()


class ProductPlanSerializer(serializers.Serializer):
    product_key = serializers.CharField()
    plan_key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    image_url = serializers.CharField(allow_null=True)
    docs_url = serializers.CharField(allow_null=True)
    note = serializers.CharField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    flat_rate = serializers.BooleanField()
    tiers = PriceTierSerializer(many=True, allow_null=True)
    free_allocation = serializers.IntegerField(allow_null=True)
    features = ProductFeatureSerializer(many=True)
    included_if = serializers.CharField(allow_null=True)
    contact_support = serializers.BooleanField(allow_null=True)
    unit_amount_usd = serializers.CharField(allow_null=True)
    current_plan = serializers.BooleanField()
    initial_billing_limit = serializers.IntegerField(allow_null=True, required=False)


class CatalogEntrySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    price_description = serializers.CharField(allow_null=True)
    icon_key = serializers.CharField(allow_null=True)
    image_url = serializers.CharField(allow_null=True)
    docs_url = serializers.CharField(allow_null=True)
    subscribed = serializers.BooleanField(allow_null=True)
    inclusion_only = serializers.BooleanField()
    contact_support = serializers.BooleanField(allow_null=True)
    legacy_product = serializers.BooleanField(allow_null=True)
    free_allocation = serializers.IntegerField(allow_null=True)
    usage_limit = serializers.IntegerField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    display_unit = serializers.CharField(allow_null=True)
    display_decimals = serializers.IntegerField(allow_null=True)
    display_divisor = serializers.FloatField(allow_null=True)
    tiered = serializers.BooleanField()
    unit_amount_usd = serializers.CharField(allow_null=True)
    tiers = PriceTierSerializer(many=True, allow_null=True)
    plans = ProductPlanSerializer(many=True, required=False)
    features = ProductBaseFeatureSerializer(many=True)
    trial = ProductTrialConfigSerializer(allow_null=True)


class BillingAddonSerializer(CatalogEntrySerializer):
    included_with_main_product = serializers.BooleanField()
    included_if = serializers.CharField(allow_null=True)
    default_unit_amount_usd = serializers.CharField(allow_null=True)


class BillingProductSerializer(CatalogEntrySerializer):
    headline = serializers.CharField(allow_null=True)
    screenshot_url = serializers.CharField(allow_null=True)
    addons = BillingAddonSerializer(many=True)


class BillingProductsSerializer(serializers.Serializer):
    results = BillingProductSerializer(many=True)


class BillingProductsSummaryFeatureSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The feature key.")
    name = serializers.CharField(help_text="The feature name, as the billing page shows it.")
    included = serializers.BooleanField(
        help_text="Whether the feature is available to the organization, trials and overrides included."
    )
    addon_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="The add-ons of this product that carry the feature. Empty when only the product carries it.",
    )


class BillingProductsSummaryAddonSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The add-on key.")
    name = serializers.CharField(help_text="The add-on name, as the billing page shows it.")
    description = serializers.CharField(allow_blank=True, help_text="What the add-on does.")
    subscribed = serializers.BooleanField(
        allow_null=True, help_text="Whether the organization subscribes to the add-on."
    )


class BillingProductsSummaryProductSerializer(BillingProductsSummaryAddonSerializer):
    key = serializers.CharField(help_text="The product key. Pass it to the product route for prices and plans.")
    name = serializers.CharField(help_text="The product name, as the billing page shows it.")
    description = serializers.CharField(allow_blank=True, help_text="What the product does.")
    subscribed = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether the organization subscribes to the product. Null for an inclusion-only product that carries no "
            "price of its own, such as Platform and support, where the plan the organization is on is what counts."
        ),
    )
    addons = BillingProductsSummaryAddonSerializer(many=True, help_text="The product's add-ons.")
    features = BillingProductsSummaryFeatureSerializer(
        many=True, help_text="The features the product and its add-ons carry, each one listed once."
    )


class BillingProductsSummarySerializer(serializers.Serializer):
    results = BillingProductsSummaryProductSerializer(many=True, help_text="Every product, add-ons included.")


class UsageKeySummarySerializer(serializers.Serializer):
    usage_key = serializers.CharField()
    usage = serializers.IntegerField(allow_null=True)
    limit = serializers.IntegerField(allow_null=True)
    todays_usage = serializers.IntegerField(allow_null=True, required=False)
    quota_limited_until = serializers.DateTimeField(allow_null=True)
    quota_limiting_suspended_until = serializers.DateTimeField(allow_null=True)


class TierUsageSerializer(serializers.Serializer):
    up_to = serializers.IntegerField(allow_null=True)
    current_usage = serializers.IntegerField()


class UsageItemSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    current_usage = serializers.IntegerField()
    usage_limit = serializers.IntegerField(allow_null=True)
    has_exceeded_limit = serializers.BooleanField()
    usage_ratio = serializers.FloatField()
    tier_usage = TierUsageSerializer(many=True, allow_null=True)


class ProductUsageSerializer(UsageItemSerializer):
    addons = UsageItemSerializer(many=True)


class ProjectUsageStatusItemSerializer(serializers.Serializer):
    """A usage status item as the project routes serve it, without the limit."""

    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    has_exceeded_limit = serializers.BooleanField()
    approaching_limit = serializers.BooleanField()
    quota_limited_until = serializers.DateTimeField(allow_null=True)
    quota_limiting_suspended_until = serializers.DateTimeField(allow_null=True)


class ProjectProductUsageStatusSerializer(ProjectUsageStatusItemSerializer):
    addons = ProjectUsageStatusItemSerializer(many=True)


class ProjectBillingUsageStatusSerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    usage_reported_through = serializers.DateField(allow_null=True)
    products = ProjectProductUsageStatusSerializer(many=True)


class UsageStatusItemSerializer(ProjectUsageStatusItemSerializer):
    usage_limit = serializers.IntegerField(allow_null=True)


class ProductUsageStatusSerializer(UsageStatusItemSerializer):
    addons = UsageStatusItemSerializer(many=True)


class BillingUsageStatusSerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    usage_reported_through = serializers.DateField(allow_null=True)
    products = ProductUsageStatusSerializer(many=True)


class BillingUsageSummarySerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    usage_reported_through = serializers.DateField(allow_null=True)
    usage_summary = UsageKeySummarySerializer(many=True)
    products = ProductUsageSerializer(many=True)


class TierSpendSerializer(serializers.Serializer):
    up_to = serializers.IntegerField(allow_null=True)
    current_amount_usd = serializers.CharField(allow_null=True)


class SpendItemSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    current_amount_usd = serializers.CharField(allow_null=True)
    current_amount_usd_before_addons = serializers.CharField(allow_null=True, required=False)
    tier_spend = TierSpendSerializer(many=True, allow_null=True)


class ProductSpendSerializer(SpendItemSerializer):
    addons = SpendItemSerializer(many=True)


class BillingSpendSummarySerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    usage_reported_through = serializers.DateField(allow_null=True)
    current_total_amount_usd = serializers.CharField(allow_null=True)
    current_total_amount_usd_after_discount = serializers.CharField(allow_null=True)
    products = ProductSpendSerializer(many=True)


class TierForecastSerializer(serializers.Serializer):
    up_to = serializers.IntegerField(allow_null=True)
    projected_usage = serializers.IntegerField(allow_null=True)
    projected_amount_usd = serializers.CharField(allow_null=True)


class ForecastItemSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CatalogKind.choices)
    key = serializers.CharField()
    usage_key = serializers.CharField(allow_null=True)
    projected_usage = serializers.IntegerField(allow_null=True)
    projected_amount_usd = serializers.CharField(allow_null=True)
    projected_amount_usd_with_limit = serializers.CharField(allow_null=True, required=False)
    tier_forecast = TierForecastSerializer(many=True, allow_null=True)


class ProductForecastSerializer(ForecastItemSerializer):
    addons = ForecastItemSerializer(many=True)


class BillingForecastSerializer(serializers.Serializer):
    billing_period = BillingPeriodSerializer(allow_null=True)
    projected_total_amount_usd = serializers.CharField(allow_null=True)
    projected_total_amount_usd_with_limit = serializers.CharField(allow_null=True)
    projected_total_amount_usd_after_discount = serializers.CharField(allow_null=True)
    projected_total_amount_usd_with_limit_after_discount = serializers.CharField(allow_null=True)
    products = ProductForecastSerializer(many=True)
    computed_at = serializers.DateTimeField()


SELF_BUILD_COST_EVENT = "self build cost estimated"


class SelfBuildCostProduct(models.TextChoices):
    PRODUCT_ANALYTICS = "product_analytics", "Product analytics"
    SESSION_REPLAY = "session_replay", "Session replay"
    FEATURE_FLAGS = "feature_flags", "Feature flags"


class SelfBuildCostOption(models.TextChoices):
    BUILD = "build", "Build their own"
    SELF_HOST = "self_host", "Self-host PostHog"


class SelfBuildCostEngineerLocation(models.TextChoices):
    UNITED_STATES = "united_states", "United States"
    CANADA_UK_AUSTRALIA = "canada_uk_australia", "Canada, UK, Australia"
    WESTERN_NORTHERN_EUROPE = "western_northern_europe", "Western and Northern Europe"
    EASTERN_EUROPE_LATIN_AMERICA = "eastern_europe_latin_america", "Eastern Europe, Latin America"
    INDIA_SOUTHEAST_ASIA = "india_southeast_asia", "India, Southeast Asia"


class SelfBuildCostReplaySearch(models.TextChoices):
    TWO_STEP = "two_step", "Two-step search"
    NATIVE = "native", "Native search"


class SelfBuildCostFlagNeed(models.TextChoices):
    TOGGLES = "toggles", "Toggles, rollouts and targeting on sent properties"
    STORED_PROPERTIES = "stored_properties", "Stored person and group properties and static cohorts"
    FLAG_CALL_EVENTS = "flag_call_events", "Flag call events for analysis"


class SelfBuildCostReductionStatus(models.TextChoices):
    ESTIMATED = "estimated", "Estimated"
    ALREADY_APPLIED = "already_applied", "Already applied"
    NEEDS_INPUT = "needs_input", "Needs input"
    NOT_ESTIMATED = "not_estimated", "Not estimated"


class SelfBuildCostInputSource(models.TextChoices):
    AGENT = "agent", "Passed in the call"
    ORGANIZATION = "organization", "Read from the organization's billing"
    DEFAULT = "default", "Build-vs-buy guide default"


class SelfBuildCostThrottle(SimpleRateThrottle):
    """Each estimate makes four uncached reads from billing, so every caller in one organization shares one
    budget. The view charges it only after the full billing access check, so a member without access cannot spend
    it for the billing owners."""

    scope = "billing_self_build_cost"
    # 20 a minute, counted in 15-second windows: a fixed window resets at once, so a burst on each side of a reset
    # reaches twice the window's budget, and a short window keeps that burst at 10.
    rate = "5/15s"
    # Assigned by SimpleRateThrottle.__init__ from the parsed rate; the stubs don't declare them.
    num_requests: int
    duration: int

    def allow_request(self, request: Request, view: Any) -> bool:
        # A counter incremented in place, because SimpleRateThrottle reads the history, appends and writes it
        # back: requests that arrive together each see a history under the limit, and all of them reach billing.
        self.key = self.get_cache_key(request, view)
        self.cache.add(self.key, 0, self.duration)
        try:
            count = self.cache.incr(self.key)
        except ValueError:
            # The window expired between the add and the incr. add again rather than set, so that of the requests
            # caught in that gap only one starts the new window and the others count against it.
            self.cache.add(self.key, 0, self.duration)
            count = self.cache.incr(self.key)
        return count <= self.num_requests

    # nosemgrep: tuple-return-prefer-dataclass -- DRF's parse_rate contract is a (num_requests, duration) pair.
    def parse_rate(self, rate: str | None) -> tuple[int | None, int | None]:
        # DRF reads only the first letter of the period, so it cannot express a window of 15 seconds.
        if rate is not None and rate.endswith("s") and rate.split("/")[1][:-1].isdigit():
            num, seconds = rate.split("/")
            return int(num), int(seconds[:-1])
        return super().parse_rate(rate)

    def wait(self) -> float:
        # The counter keeps no timestamps for SimpleRateThrottle.wait to read, so retry after the whole window.
        return float(self.duration)

    def get_cache_key(self, request: Request, view: Any) -> str:
        return self.cache_format % {"scope": self.scope, "ident": str(view.organization.id)}


MAX_MONTHLY_VOLUME = 10**15


@extend_schema_field({"type": "number", "minimum": 0, "maximum": MAX_MONTHLY_VOLUME})
class MonthlyVolumeField(serializers.IntegerField):
    """A whole number of events, recordings or requests a month.

    The schema says number, not integer, because the API codegen clamps every integer bound to the int32 maximum
    (about 2.1 billion). The MCP tool would then refuse real monthly event volumes. The field still accepts only
    whole numbers.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(min_value=0, max_value=MAX_MONTHLY_VOLUME, **kwargs)


class SelfBuildCostRequestSerializer(serializers.Serializer):
    """Every field is optional. A missing field comes from the organization's billing, or else from the
    defaults in PostHog's build-vs-buy guide, and the response labels which."""

    products_replaced = serializers.ListField(
        child=serializers.ChoiceField(choices=SelfBuildCostProduct.choices),
        max_length=len(SelfBuildCostProduct.choices),
        required=False,
        allow_empty=False,
        help_text="The PostHog products the build or self-host would replace. Omit to use every product with spend "
        "on the organization's current bill. Pass it when the user asks about fewer products.",
    )
    option = serializers.ChoiceField(
        choices=SelfBuildCostOption.choices,
        required=False,
        help_text="build: replace PostHog with their own system. self_host: run PostHog on their own "
        "infrastructure. Defaults to build. Use self_host only when the user asks about self-hosting.",
    )
    events_per_month = MonthlyVolumeField(
        required=False,
        help_text="Events a month. Omit to use this billing period's projected events from the organization's bill.",
    )
    recordings_per_month = MonthlyVolumeField(
        required=False,
        help_text="Web and mobile recordings a month. Omit to use the projected recordings from the bill.",
    )
    feature_flag_requests_per_month = MonthlyVolumeField(
        required=False,
        help_text="Feature flag requests a month. Omit to use the projected requests from the bill.",
    )
    retention_months = serializers.IntegerField(
        min_value=1,
        max_value=120,
        required=False,
        help_text="Months of data the team needs to keep. Recorded with the estimate but not priced: pass "
        "storage_monthly_usd to price storage.",
    )
    engineer_cost_per_year_usd = serializers.FloatField(
        min_value=1,
        max_value=10_000_000,
        required=False,
        help_text="What one engineer costs the company a year, all in (salary, taxes, benefits, equipment), in USD. "
        "Omit to use the default for engineer_location.",
    )
    engineer_location = serializers.ChoiceField(
        choices=SelfBuildCostEngineerLocation.choices,
        required=False,
        help_text="Where the engineers are based, or would be hired. Picks the engineer cost default.",
    )
    engineer_country = serializers.RegexField(
        regex=r"^[A-Za-z]{2}$",
        required=False,
        help_text="ISO 3166-1 alpha-2 code of the country where the engineers are based or would be hired, for "
        "example DE. Picks engineer_location when the country sits in one row of the guide's table. A country in "
        "no row is treated as unknown, and the response says so: then pass engineer_location with the closest "
        "match. Ignored when engineer_location or engineer_cost_per_year_usd is given.",
    )
    build_engineer_months = serializers.FloatField(
        min_value=0,
        max_value=10_000,
        required=False,
        help_text="Engineer-months to build or set up the alternative. Omit to use the guide's default. Pass 0 to "
        "check the result when the user expects a very fast build.",
    )
    maintenance_fte = serializers.FloatField(
        min_value=0,
        max_value=1_000,
        required=False,
        help_text="The team's own estimate of ongoing headcount, in full-time engineers, including on-call. Omit to "
        "use the guide's staffing default for the volume.",
    )
    infra_monthly_usd = serializers.FloatField(
        min_value=0,
        max_value=1_000_000_000,
        required=False,
        help_text="Monthly infrastructure cost of the alternative, in USD. Omit to use the guide's default, which "
        "exists only for events.",
    )
    storage_monthly_usd = serializers.FloatField(
        min_value=0,
        max_value=1_000_000_000,
        required=False,
        help_text="Monthly storage cost in USD, on top of infra_monthly_usd. The infrastructure default already "
        "includes storage, so pass this only with the team's own figure.",
    )
    replay_search = serializers.ChoiceField(
        choices=SelfBuildCostReplaySearch.choices,
        required=False,
        help_text="Session replay only. two_step: another analytics tool finds sessions. native: filtering inside "
        "the replay tool. Defaults to two_step.",
    )
    mobile_platforms = serializers.IntegerField(
        min_value=0,
        max_value=2,
        required=False,
        help_text="Session replay only. Mobile platforms (iOS, Android) a replay build must record. Defaults to 0.",
    )
    flag_needs = serializers.ListField(
        child=serializers.ChoiceField(choices=SelfBuildCostFlagNeed.choices),
        max_length=len(SelfBuildCostFlagNeed.choices),
        required=False,
        allow_empty=False,
        help_text="Feature flags only. What the flag build must do. toggles is always included. Defaults to "
        "toggles only.",
    )
    sampling_rate = serializers.FloatField(
        min_value=0.01,
        max_value=1,
        required=False,
        help_text="Share of events and recordings the user would keep with sampling, between 0.01 and 1. Used to "
        "price the sampling reduction on the organization's own tiers.",
    )
    drop_events_share = serializers.FloatField(
        min_value=0,
        max_value=0.99,
        required=False,
        help_text="Share of events the user could stop sending because nobody uses them. Used to price that "
        "reduction on the organization's own tiers.",
    )
    events_share_replaced = serializers.FloatField(
        min_value=0.01,
        max_value=1,
        required=False,
        help_text="Share of events the build would take over, between 0.01 and 1, when the user keeps the rest on "
        "PostHog. Defaults to 1. The build is sized for that share, and the events left on PostHog are priced on the "
        "organization's tiers.",
    )
    person_processing = serializers.BooleanField(
        required=False,
        help_text="Whether the build needs person processing: identified users, person properties, and joining "
        "anonymous activity to logged-in users. Ask the user. Omit to use the share of identified events on the bill. "
        "True prices identified events at twice the compute by default and keeps them on the PostHog side. False leaves persons "
        "out of both sides.",
    )
    person_processing_extra_fte = serializers.FloatField(
        min_value=0,
        max_value=100,
        required=False,
        help_text="The team's estimate of extra ongoing headcount for person processing. Has no default, so the "
        "estimate leaves it out when omitted. Ask the team.",
    )
    person_processing_extra_build_months = serializers.FloatField(
        min_value=0,
        max_value=600,
        required=False,
        help_text="The team's estimate of extra engineer-months to build person processing. Has no default. Ask "
        "the team.",
    )
    person_processing_compute_factor = serializers.FloatField(
        min_value=1,
        max_value=10,
        required=False,
        help_text="How many times the compute of an anonymous event an event with person processing needs. "
        "Defaults to 2, a planning figure. Pass the team's own figure when they have one.",
    )
    prepaid_credit_discount = serializers.FloatField(
        min_value=0,
        max_value=0.99,
        required=False,
        help_text="The discount an annual plan got on its prepaid credits, as a share: 0.2 for 20%. The bill shows "
        "usage before this discount, so without it the PostHog cost of an annual plan is too high. When the "
        "caveats say the organization is on an annual plan, ask the user for the discount and pass it.",
    )

    def validate_products_replaced(self, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    def validate_flag_needs(self, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class SelfBuildCostBySalarySerializer(serializers.Serializer):
    min_location_salary = serializers.FloatField(help_text=SELF_BUILD_COST_DEFINITIONS["min_location_salary"])
    max_location_salary = serializers.FloatField(help_text=SELF_BUILD_COST_DEFINITIONS["max_location_salary"])


class SelfBuildCostPer(models.TextChoices):
    ONE_TIME = "one_time", "One-time"
    YEAR = "year", "Per year"


class SelfBuildCostLineItemSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    per = serializers.ChoiceField(
        choices=SelfBuildCostPer.choices, help_text="Whether cost_usd is paid once or each year."
    )
    cost_usd = SelfBuildCostBySalarySerializer()
    basis = serializers.CharField(help_text="How the line is worked out.")


class SelfBuildCostEngineerCostBasis(models.TextChoices):
    AGENT_COST = "agent_cost", "Agent cost"
    AGENT_LOCATION = "agent_location", "Agent location"
    COUNTRY = "country", "Country"
    UNKNOWN_LOCATION = "unknown_location", "Unknown location"


class SelfBuildCostBuildSerializer(serializers.Serializer):
    engineer_location = serializers.ChoiceField(
        choices=SelfBuildCostEngineerLocation.choices,
        allow_null=True,
        help_text=SELF_BUILD_COST_DEFINITIONS["engineer_location"],
    )
    engineer_cost_basis = serializers.ChoiceField(
        choices=SelfBuildCostEngineerCostBasis.choices, help_text=SELF_BUILD_COST_DEFINITIONS["engineer_cost_basis"]
    )
    engineer_cost_per_year_usd = SelfBuildCostBySalarySerializer()
    build_engineer_months = serializers.FloatField(help_text=SELF_BUILD_COST_DEFINITIONS["build_engineer_months"])
    maintenance_fte = serializers.FloatField(help_text=SELF_BUILD_COST_DEFINITIONS["maintenance_fte"])
    one_time_usd = SelfBuildCostBySalarySerializer()
    yearly_usd = SelfBuildCostBySalarySerializer()
    total_over_horizon_usd = SelfBuildCostBySalarySerializer()
    line_items = SelfBuildCostLineItemSerializer(many=True)


class SelfBuildCostPostHogSerializer(serializers.Serializer):
    monthly_usd = serializers.FloatField(help_text="After the organization's discount.")
    monthly_usd_before_discount = serializers.FloatField()
    yearly_usd = serializers.FloatField()
    total_over_horizon_usd = serializers.FloatField()
    lines = serializers.DictField(child=serializers.FloatField(), help_text="Monthly cost per bill line.")
    kept_on_posthog_monthly_usd = serializers.FloatField(
        help_text=SELF_BUILD_COST_DEFINITIONS["kept_on_posthog_monthly_usd"]
    )


class SelfBuildCostReductionSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    status = serializers.ChoiceField(choices=SelfBuildCostReductionStatus.choices)
    monthly_saving_usd = serializers.FloatField(allow_null=True)
    note = serializers.CharField()


def _by_salary_field(name: str) -> SelfBuildCostBySalarySerializer:
    return SelfBuildCostBySalarySerializer(help_text=SELF_BUILD_COST_DEFINITIONS[name])


class SelfBuildCostHeadcountSerializer(serializers.Serializer):
    monthly_left_for_engineers_usd = _by_salary_field("monthly_left_for_engineers_usd")
    monthly_left_for_engineers_after_reductions_usd = _by_salary_field(
        "monthly_left_for_engineers_after_reductions_usd"
    )
    headcount_to_beat_current_bill = _by_salary_field("headcount_to_beat_current_bill")
    headcount_to_beat_reduced_bill = _by_salary_field("headcount_to_beat_reduced_bill")
    headcount_to_beat_current_bill_if_build_is_free = _by_salary_field(
        "headcount_to_beat_current_bill_if_build_is_free"
    )
    typical_headcount_for_volume = serializers.FloatField(
        help_text=SELF_BUILD_COST_DEFINITIONS["typical_headcount_for_volume"]
    )
    minimum_headcount_to_own_it = serializers.FloatField(
        help_text=SELF_BUILD_COST_DEFINITIONS["minimum_headcount_to_own_it"]
    )
    team_headcount_estimate = serializers.FloatField(
        allow_null=True, help_text=SELF_BUILD_COST_DEFINITIONS["team_headcount_estimate"]
    )


class SelfBuildCostInputSerializer(serializers.Serializer):
    name = serializers.CharField()
    value = serializers.JSONField(allow_null=True)
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=SelfBuildCostInputSource.choices,
        help_text="agent: passed in the call. organization: read from the organization's billing. default: the "
        "build-vs-buy guide's default.",
    )
    note = serializers.CharField(allow_null=True)


class SelfBuildCostSerializer(serializers.Serializer):
    model_version = serializers.CharField()
    option = serializers.ChoiceField(choices=SelfBuildCostOption.choices)
    products_replaced = serializers.ListField(child=serializers.ChoiceField(choices=SelfBuildCostProduct.choices))
    horizon_months = serializers.IntegerField()
    self_build = SelfBuildCostBuildSerializer()
    posthog_current = SelfBuildCostPostHogSerializer()
    posthog_after_reductions = SelfBuildCostPostHogSerializer()
    reductions = SelfBuildCostReductionSerializer(many=True)
    headcount = SelfBuildCostHeadcountSerializer()
    engineer_cost_by_location = serializers.DictField(
        child=SelfBuildCostBySalarySerializer(), help_text=SELF_BUILD_COST_DEFINITIONS["engineer_cost_by_location"]
    )
    inputs = SelfBuildCostInputSerializer(many=True)
    caveats = serializers.ListField(child=serializers.CharField())
    summary = serializers.CharField()
    definitions = serializers.DictField(
        child=serializers.CharField(), help_text="What each field in this response means, keyed by field name."
    )


class BillingInvoiceSerializer(serializers.Serializer):
    id = serializers.CharField()
    number = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=["open", "paid", "uncollectible", "void"])
    currency = serializers.CharField(allow_null=True)
    subtotal = serializers.CharField()
    total = serializers.CharField()
    amount_due = serializers.CharField()
    amount_paid = serializers.CharField()
    period_start = serializers.DateTimeField()
    period_end = serializers.DateTimeField()
    created = serializers.DateTimeField(allow_null=True)
    due_date = serializers.DateTimeField(allow_null=True)


class BillingInvoicesSerializer(serializers.Serializer):
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = BillingInvoiceSerializer(many=True)


class ProductLimitSerializer(serializers.Serializer):
    key = serializers.CharField()
    limit_usd = serializers.IntegerField(allow_null=True)
    next_period_limit_usd = serializers.IntegerField(allow_null=True)
    spend_usd = serializers.CharField(allow_null=True)
    reached = serializers.BooleanField()


class BillingLimitsSerializer(serializers.Serializer):
    results = ProductLimitSerializer(many=True)


class BillingProjectSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(
        allow_null=True,
        help_text="The project's name, or null when the organization deleted the project after it reported usage.",
    )
    deleted = serializers.BooleanField()


class BillingProjectsSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = BillingProjectSerializer(many=True)


class PaginatedBillingTimeSeriesPointListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = BillingTimeSeriesPointSerializer(many=True)


class PaginatedBillingSpendTimeSeriesListSerializer(PaginatedBillingTimeSeriesPointListSerializer):
    pricing_reset_dates = serializers.ListField(
        child=serializers.DateField(),
        required=False,
        help_text=(
            "Usage dates (YYYY-MM-DD) in the requested range where the organization's known reported billing-period "
            "assignment changes. These dates can differ from subscription renewal dates. Organization-wide, even on "
            "filtered or project-scoped responses, and independent of interval and pagination. An empty or omitted list "
            "does not establish whether a renewal occurred."
        ),
    )


class OrganizationTimeseriesRequestSerializer(BillingUsageRequestSerializer):
    """The root series read's parameters, with its cursor paging expressed the API's way: `limit`
    and `cursor` in the request, `next` and `previous` links in the response."""

    page_size = None  # type: ignore[assignment]
    after = None  # type: ignore[assignment]
    limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=1000,
        help_text=(
            "Series per page, ranked by total, with a `next` link for the page after. Requires a project "
            "breakdown and is ignored without one. Omit it to get every series at once."
        ),
    )
    cursor = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=512,
        help_text="The cursor from a previous page's `next` link. Opaque. Ignored without `limit`.",
    )


class OrganizationUsageTimeseriesRequestSerializer(OrganizationTimeseriesRequestSerializer):
    """The usage series' parameters. Breaking usage down by project also takes the product dimension."""

    breakdowns = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=(
            "JSON-encoded array of breakdown dimensions. Omit it for one series across the whole "
            'organization. Pass `["type"]` for a series per product. Pass `["type","team"]` for a '
            'series per product per project. To break usage down by project, pass `"type"` with '
            '`"team"`: billing counts usage per product, and the counts do not add up across products.'
        ),
    )

    def validate_breakdowns(self, value: Optional[str]) -> Optional[str]:
        value = super().validate_breakdowns(value)
        if not value:
            return value
        if json.loads(value) not in ([], ["type"], ["type", "team"]):
            raise serializers.ValidationError(USAGE_BREAKDOWNS_MESSAGE)
        return value


class OrganizationExportRequestSerializer(OrganizationTimeseriesRequestSerializer):
    """The spend series' parameters for a file, which carries every series at once."""

    limit = None  # type: ignore[assignment]
    cursor = None  # type: ignore[assignment]


class OrganizationUsageExportRequestSerializer(OrganizationUsageTimeseriesRequestSerializer):
    """The usage series' parameters for a file, which carries every series at once."""

    limit = None  # type: ignore[assignment]
    cursor = None  # type: ignore[assignment]


class BillingExportTimeout(APIException):
    """Billing did not produce the file in time. A 400, because asking for less fixes it."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "billing_export_timeout"
    default_detail = "This export took too long. Select fewer projects or a shorter date range."


INCLUDE_PLANS = OpenApiParameter(
    "include_plans",
    bool,
    OpenApiParameter.QUERY,
    description="Add the `plans` list to each product and add-on. Most of the payload.",
    default=False,
)


class BillingInvoiceListParamsSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        required=False, choices=["open", "paid", "uncollectible", "void"], help_text="Only invoices in this state."
    )
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100, help_text="Invoices per page.")
    cursor = serializers.CharField(required=False, help_text="The cursor from a previous page.")


class BillingReadViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """What the organization and project billing routes share. That is the throttles, the grants in
    billing's token, the project scoping, and the series and export reads."""

    scope_object = "billing"
    scope_object_write_actions: list[str] = []
    throttle_classes = [BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle]
    # Opt into the generated schema. The MCP scaffolding and generated clients read it from there.
    force_include_in_api_docs = True

    def dangerously_get_queryset(self):
        """Nothing here is a model. The browsable API still asks for a queryset to build its filter
        form, and the routing mixin would filter a real one by organization. An empty queryset
        satisfies both and serves nothing."""
        return Organization.objects.none()

    def _manager(self) -> BillingManager:
        license = get_cached_instance_license()
        user = self.request.user if isinstance(self.request.user, User) and self.request.user.distinct_id else None
        return BillingManager(license, user, ip_address=get_trusted_client_ip(self.request))

    def _grants(self, request: Request, organization: Organization) -> EffectiveBillingGrants:
        user = request.user if isinstance(request.user, User) else None
        grants = effective_billing_grants(
            organization=organization, user=user, authenticator=getattr(request, "successful_authenticator", None)
        )
        if not grants.grants_anything:
            raise PermissionDenied(BILLING_ACCESS_DENIED)
        return grants

    @staticmethod
    def _include_plans(request: Request) -> bool:
        return str(request.query_params.get("include_plans", "")).lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _covers(grants: EffectiveBillingGrants, level: BillingEntitlement) -> bool:
        return level.value in grants.entitlements

    @classmethod
    def _require(
        cls, grants: EffectiveBillingGrants, level: BillingEntitlement, *, whole_organization: bool = False
    ) -> None:
        """Refuse here what billing would refuse, so a caller below the level never costs a call."""
        if not cls._covers(grants, level):
            raise PermissionDenied(BILLING_ACCESS_DENIED)
        if whole_organization and grants.projects is not None:
            raise PermissionDenied("This resource is an organization total and needs a whole-organization credential.")

    def _visible_projects(
        self, request: Request, grants: EffectiveBillingGrants, organization: Organization
    ) -> set[int] | None:
        """The projects this caller may see, or None when their reads are not narrowed by
        visibility. Below full access a caller's billing reads cover the projects they can see,
        applied per request as the usage and spend reads do today, and the set always names the
        projects, so a project deleted since its usage was reported is never in it.

        A caller who can see none is refused here rather than handed an empty set, because an
        empty set of projects reads downstream as no filter at all.
        """
        user = request.user if isinstance(request.user, User) else None
        if user is None or self._covers(grants, BillingEntitlement.FULL_ACCESS):
            return None
        visible = set(visible_team_ids(user, organization))
        if not visible:
            raise PermissionDenied(BILLING_ACCESS_DENIED)
        return visible

    def _scope_projects(
        self,
        request: Request,
        grants: EffectiveBillingGrants,
        organization: Organization,
        params: dict[str, Any],
        *,
        for_export: bool = False,
    ) -> dict[int, str]:
        """Narrow `params["team_ids"]` to the projects the caller may read, and return their names."""
        requested = json.loads(params["team_ids"]) if params.get("team_ids") else None
        visible = self._visible_projects(request, grants, organization)
        scoped: list[int] | None
        if grants.projects is None and visible is None:
            # A whole-organization caller may name any project the organization has reported usage
            # for, deleted ones included, as the projects read lists them. Billing scopes the read
            # to the organization, so an id it never reported yields nothing.
            scoped = sorted(set(requested)) if requested is not None else None
        else:
            allowed = set(grants.projects) if grants.projects is not None else set()
            # The credential's own reach is settled before the request narrows it. A filter of no
            # projects reads downstream as no filter at all, so nothing here may resolve to one.
            if grants.projects is not None and not allowed:
                raise PermissionDenied(BILLING_ACCESS_DENIED)
            if visible is not None:
                allowed = visible if grants.projects is None else allowed & visible
                if not allowed:
                    # The credential and what the caller can see overlap in nothing.
                    raise PermissionDenied(BILLING_ACCESS_DENIED)
            scoped = sorted(allowed if requested is None else allowed.intersection(requested))
            if requested is not None and not scoped:
                raise PermissionDenied("The credential does not cover the requested projects.")
        if for_export and visible is not None:
            # Below full access an export also needs export access on each project, as the root
            # exports require.
            user = cast(User, request.user)
            scoped = sorted(exportable_team_ids(user, organization, scoped or []))
            if not scoped:
                raise PermissionDenied("You do not have permission to export data.")
        if scoped is not None:
            params["team_ids"] = json.dumps(scoped)
        named = Team.objects.filter(organization=organization)
        if scoped is not None:
            named = named.filter(id__in=scoped)
        teams_map = dict(named.values_list("id", "name"))
        params["teams_map"] = {str(team_id): name for team_id, name in teams_map.items()}
        return teams_map

    def _timeseries(
        self,
        request: Request,
        kind: str,
        serializer_class: type[serializers.Serializer],
        *,
        pinned_team_ids: list[int] | None = None,
    ) -> Response:
        """The usage or spend series. A route that names a project passes its teams as
        `pinned_team_ids`, and the scoping treats the read as a request for those teams."""
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.USAGE_READ)
        serializer = serializer_class(data=request.GET)
        serializer.is_valid(raise_exception=True)
        params = {key: value for key, value in serializer.validated_data.items() if value is not None}
        if pinned_team_ids is not None:
            params["team_ids"] = json.dumps(pinned_team_ids)
        # Billing pages with page_size and after. The API calls the same two limit and cursor.
        if "limit" in params:
            params["page_size"] = params.pop("limit")
        if "cursor" in params:
            params["after"] = params.pop("cursor")
        teams_map = self._scope_projects(request, grants, organization, params)
        try:
            data = self._manager().get_organization_timeseries(organization, grants, kind, params)
        except requests.Timeout:
            # As on the root reads: the person is told what to ask for instead, not shown a 500.
            raise BillingQueryTimeout()
        results = data.get("results", [])
        # Names the folded "all other projects" row and any project deleted since it reported, as the root read does.
        _resolve_team_labels(results, teams_map)
        return Response(
            {
                "count": data.get("total_count", len(results)),
                "next": self._cursor_url(request, data.get("next")),
                "previous": self._previous_url(request, data.get("previous")),
                "results": results,
                # Older billing deployments have no annotation metadata; do not infer a reset.
                **({"pricing_reset_dates": data.get("pricing_reset_dates", [])} if kind == "spend" else {}),
            }
        )

    def _export(
        self,
        request: Request,
        kind: str,
        serializer_class: type[serializers.Serializer],
        *,
        pinned_team_ids: list[int] | None = None,
    ) -> StreamingHttpResponse:
        """The usage or spend rows as a CSV, streamed from billing's organization export route
        under the same scoping as the series, with project names written in as it passes."""
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.USAGE_READ)
        serializer = serializer_class(data=request.GET)
        serializer.is_valid(raise_exception=True)
        params = {key: value for key, value in serializer.validated_data.items() if value is not None}
        if pinned_team_ids is not None:
            params["team_ids"] = json.dumps(pinned_team_ids)
        teams_map = self._scope_projects(request, grants, organization, params, for_export=True)
        # The names go into the file here, not into the request.
        params.pop("teams_map", None)
        # Taken before billing is asked and given back when the download ends, as the root exports do.
        slot = _take_export_stream_slot(request.user)
        try:
            try:
                upstream = self._manager().get_organization_export(organization, grants, kind, params)
            except requests.Timeout:
                raise BillingExportTimeout()
        except BaseException:
            _release_export_stream_slot(slot)
            raise
        lines = _rewrite_csv_labels(upstream.iter_content(chunk_size=8192), teams_map)
        accepts_gzip = "gzip" in request.META.get("HTTP_ACCEPT_ENCODING", "").lower()
        response = streaming_response(
            _released_after(_stream_chunks(upstream, _gzip_stream(lines) if accepts_gzip else lines), slot),
            content_type=upstream.headers.get("Content-Type", "text/csv"),
        )
        if accepts_gzip:
            response["Content-Encoding"] = "gzip"
        patch_vary_headers(response, ("Accept-Encoding",))
        response["Content-Disposition"] = upstream.headers.get(
            "Content-Disposition", f'attachment; filename="posthog_{kind}_export.csv"'
        )
        return response

    def _cursor_url(self, request: Request, cursor: Optional[str]) -> Optional[str]:
        """The same request with the cursor swapped, so limit and any filter carry across pages."""
        if not cursor:
            return None
        params = request.query_params.copy()
        params["cursor"] = cursor
        return request.build_absolute_uri(f"{request.path}?{params.urlencode()}")

    def _previous_url(self, request: Request, cursor: Optional[str]) -> Optional[str]:
        """The page before this one. Billing names the first page with an empty cursor, and the
        link to it is the same request without one."""
        if cursor is None:
            return None
        if cursor == "":
            params = request.query_params.copy()
            params.pop("cursor", None)
            return request.build_absolute_uri(f"{request.path}?{params.urlencode()}")
        return self._cursor_url(request, cursor)

    def _features(self, request: Request) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        data = self._manager().get_organization_features(organization, grants)
        return Response({"available_product_features": data.get("available_product_features", [])})

    def _products_summary(self, request: Request) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        data = self._manager().get_organization_products_summary(organization, grants)
        return Response({"results": data.get("products", [])})


@extend_schema(extensions={"x-product": "billing"})
class OrganizationBillingViewSet(BillingReadViewSet):
    """Read billing state for an organization: subscription, products, features and usage.

    The schema attributes every operation here to the billing product. Without that the route
    puts them under organizations, and the MCP tool scaffold, which matches by product, drops
    the billing tools that name them.
    """

    scope_object_read_actions = [
        "subscription",
        "features",
        "products",
        "product",
        "summary",
        "usage",
        "usage_status",
        "spend",
        "forecast",
        "usage_timeseries",
        "spend_timeseries",
        "usage_export",
        "spend_export",
        "invoices",
        "invoice_content",
        "limits",
        "projects",
        "self_build_cost",
    ]
    permission_classes = [permissions.IsAuthenticated, OrganizationMemberPermissions]
    # The project billing routes share these paths' suffixes, but they read one project, not the organization.
    schema_org_paths_are_not_duplicates = True

    @extend_schema(
        operation_id="billing_subscription_retrieve",
        summary="Get the organization's subscription",
        responses={200: OpenApiResponse(response=BillingSubscriptionSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="subscription")
    def subscription(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        data = self._manager().get_organization_subscription(organization, grants)
        license = get_cached_instance_license()
        trial = data.get("trial")
        body: dict[str, Any] = {
            "customer_id": data.get("provider_customer_id"),
            "has_active_subscription": data.get("has_active_subscription", False),
            "subscription_level": data.get("subscription_level"),
            "billing_plan": data.get("billing_plan"),
            "billing_provider": ORGANIZATION_BILLING_PROVIDER.get(data.get("billing_provider") or "", None),
            "is_annual_plan_customer": data.get("is_annual_plan_customer", False),
            "billing_period": _billing_period(data.get("billing_period")),
            "trial": (
                {
                    "type": trial.get("type"),
                    "status": trial.get("status"),
                    "target": trial.get("target"),
                    "expires_at": _iso(trial.get("expires_at")),
                }
                if trial
                else None
            ),
            "free_trial_until": _iso((data.get("free_trial") or {}).get("expires_at")),
            "discount_percent": data.get("discount_percent"),
            "discount_amount_usd": data.get("discount_amount_usd"),
            "amount_off_expires_at": _iso(data.get("amount_off_expires_at")),
            "startup_program_label": data.get("startup_program_label"),
            "startup_program_label_previous": data.get("startup_program_label_previous"),
            "billing_portal_url": f"{settings.SITE_URL}/api/organizations/{organization.id}/billing/portal",
            "license": {"plan": license.plan if license else None},
            "billing_managed_by_partner": billing_managed_by_partner(organization),
        }
        vercel_integration = OrganizationIntegration.objects.filter(
            organization=organization, kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL
        ).first()
        if vercel_integration and vercel_integration.integration_id:
            account_url = vercel_integration.config.get("account", {}).get("url", "")
            if account_url:
                body["invoices_url"] = f"{account_url}/invoices"
        return Response(body, status=status.HTTP_200_OK)

    @extend_schema(
        operation_id="billing_features_retrieve",
        summary="Get the features the organization's plans include",
        responses={200: OpenApiResponse(response=BillingFeaturesSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="features")
    def features(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._features(request)

    @extend_schema(
        operation_id="billing_products_summary_retrieve",
        summary="Get every product in summary",
        responses={200: OpenApiResponse(response=BillingProductsSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="products/summary")
    def summary(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._products_summary(request)

    @extend_schema(
        operation_id="billing_products_list",
        summary="List the organization's products",
        parameters=[INCLUDE_PLANS],
        responses={200: OpenApiResponse(response=BillingProductsSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="products")
    def products(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        data = self._manager().get_organization_products(
            organization, grants, include_plans=self._include_plans(request)
        )
        return Response({"results": data.get("products", [])})

    @extend_schema(
        operation_id="billing_products_retrieve",
        summary="Get one product",
        parameters=[
            OpenApiParameter("product_key", str, OpenApiParameter.PATH, description="The product's key."),
            INCLUDE_PLANS,
        ],
        responses={200: OpenApiResponse(response=BillingProductSerializer)},
    )
    # The product route takes any word after products/, so it has to leave summary/ to the
    # summary action, which the router registers after it.
    @action(methods=["GET"], detail=False, url_path=r"products/(?P<product_key>(?!summary/?$)[^/.]+)")
    def product(self, request: Request, *args: Any, product_key: str = "", **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        data = self._manager().get_organization_products(
            organization, grants, include_plans=self._include_plans(request), product_key=product_key
        )
        return Response(data.get("product"))

    @extend_schema(
        operation_id="billing_spend_summary_retrieve",
        summary="Get spend so far this billing period",
        responses={200: OpenApiResponse(response=BillingSpendSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="spend")
    def spend(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        data = self._manager().get_organization_spend(organization, grants)
        return Response({**data, "billing_period": _billing_period(data.get("billing_period"))})

    @extend_schema(
        operation_id="billing_forecast_retrieve",
        summary="Get the forecast for the rest of the billing period",
        responses={200: OpenApiResponse(response=BillingForecastSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="forecast")
    def forecast(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        data = self._manager().get_organization_forecast(organization, grants)
        return Response(
            {
                **data,
                "billing_period": _billing_period(data.get("billing_period")),
                "computed_at": _iso(data.get("computed_at")),
            }
        )

    @extend_schema(
        operation_id="billing_usage_timeseries_retrieve",
        summary="Usage over time",
        parameters=[OrganizationUsageTimeseriesRequestSerializer],
        responses={200: OpenApiResponse(response=PaginatedBillingTimeSeriesPointListSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage/timeseries")
    def usage_timeseries(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._timeseries(request, "usage", OrganizationUsageTimeseriesRequestSerializer)

    @extend_schema(
        operation_id="billing_spend_timeseries_retrieve",
        summary="Spend over time",
        parameters=[OrganizationTimeseriesRequestSerializer],
        responses={200: OpenApiResponse(response=PaginatedBillingSpendTimeSeriesListSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="spend/timeseries")
    def spend_timeseries(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._timeseries(request, "spend", OrganizationTimeseriesRequestSerializer)

    @extend_schema(
        operation_id="billing_usage_export_download",
        summary="Export usage as CSV",
        parameters=[OrganizationUsageExportRequestSerializer],
        responses={(200, "text/csv"): OpenApiResponse(response=bytes)},
    )
    @action(
        methods=["GET"],
        detail=False,
        url_path="usage/export",
        # The legacy exports' budget as well, so a person starts files at the same rate on either route.
        throttle_classes=[BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle, BillingExportThrottle],
    )
    def usage_export(self, request: Request, *args: Any, **kwargs: Any) -> StreamingHttpResponse:
        return self._export(request, "usage", OrganizationUsageExportRequestSerializer)

    @extend_schema(
        operation_id="billing_spend_export_download",
        summary="Export spend as CSV",
        parameters=[OrganizationExportRequestSerializer],
        responses={(200, "text/csv"): OpenApiResponse(response=bytes)},
    )
    @action(
        methods=["GET"],
        detail=False,
        url_path="spend/export",
        # The legacy exports' budget as well, so a person starts files at the same rate on either route.
        throttle_classes=[BillingReadBurstRateThrottle, BillingReadSustainedRateThrottle, BillingExportThrottle],
    )
    def spend_export(self, request: Request, *args: Any, **kwargs: Any) -> StreamingHttpResponse:
        return self._export(request, "spend", OrganizationExportRequestSerializer)

    @extend_schema(
        operation_id="billing_invoices_list",
        summary="List the organization's invoices",
        parameters=[BillingInvoiceListParamsSerializer],
        responses={200: OpenApiResponse(response=BillingInvoicesSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="invoices")
    def invoices(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        params = BillingInvoiceListParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = self._manager().get_organization_invoices(organization, grants, **params.validated_data)
        results = [
            {
                **invoice,
                "period_start": _iso(invoice.get("period_start")),
                "period_end": _iso(invoice.get("period_end")),
                "created": _iso(invoice.get("created")),
                "due_date": _iso(invoice.get("due_date")),
            }
            for invoice in data.get("results", [])
        ]
        return Response(
            {
                "next": self._cursor_url(request, data.get("next")),
                "previous": self._cursor_url(request, data.get("previous")),
                "results": results,
            }
        )

    @extend_schema(
        operation_id="billing_invoices_content_retrieve",
        parameters=[OpenApiParameter("invoice_id", str, OpenApiParameter.PATH, description="The invoice's id.")],
        summary="Download an invoice as PDF",
        responses={(200, "application/pdf"): OpenApiResponse(response=bytes)},
    )
    @action(methods=["GET"], detail=False, url_path=r"invoices/(?P<invoice_id>[^/.]+)/content")
    def invoice_content(
        self, request: Request, *args: Any, invoice_id: str = "", **kwargs: Any
    ) -> StreamingHttpResponse:
        """The invoice document, streamed from the billing provider by PostHog under the same access
        check as the list. The provider's own link never reaches the client."""
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        url = self._manager().get_organization_invoice_pdf_url(organization, grants, invoice_id)
        upstream = fetch_invoice_document(url)
        if upstream.status_code != 200:
            upstream.close()
            raise NotFound(f"No document for invoice {invoice_id}.")
        return streaming_response(
            document_chunks(upstream),
            content_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{invoice_id}.pdf"'},
        )

    @extend_schema(
        operation_id="billing_project_list",
        summary="List the projects with usage",
        description=(
            "Every project the organization has reported usage for, deleted ones included, so a caller knows "
            "which ids a project breakdown or a team_ids filter can name. Below full billing access the list is "
            "the projects the caller can see."
        ),
        responses={200: OpenApiResponse(response=BillingProjectsSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="projects")
    def projects(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.USAGE_READ)
        # Settled before this calls billing, so a caller who may see nothing never costs a request.
        # A deleted project cannot be checked against what a member can see, so it is not listed for them.
        visible = self._visible_projects(request, grants, organization)
        reported = [
            int(item["id"])
            for item in self._manager().get_organization_projects(organization, grants).get("results", [])
        ]
        if visible is not None:
            reported = [team_id for team_id in reported if team_id in visible]
        names = dict(Team.objects.filter(organization=organization, id__in=reported).values_list("id", "name"))
        results = [
            {"id": team_id, "name": names.get(team_id), "deleted": team_id not in names} for team_id in sorted(reported)
        ]
        return Response({"count": len(results), "next": None, "previous": None, "results": results})

    @extend_schema(
        operation_id="billing_limits_retrieve",
        summary="Get the organization's spend limits",
        responses={200: OpenApiResponse(response=BillingLimitsSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="limits")
    def limits(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        return Response({"results": self._manager().get_organization_limits(organization, grants).get("results", [])})

    @validated_request(
        SelfBuildCostRequestSerializer,
        responses={200: OpenApiResponse(response=SelfBuildCostSerializer)},
        operation_id="billing_self_build_cost_create",
        summary="Estimate what building or self-hosting would cost against PostHog",
        description="Runs PostHog's build-vs-buy cost model on the organization's own usage, bill and price tiers. "
        "It reads only, despite the POST.",
    )
    @action(
        methods=["POST"],
        detail=False,
        url_path="self_build_cost",
    )
    def self_build_cost(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        throttle = SelfBuildCostThrottle()
        if not throttle.allow_request(request, self):
            raise Throttled(wait=throttle.wait())
        manager = self._manager()
        billing = org_billing_from_payloads(
            manager.get_organization_forecast(organization, grants),
            manager.get_organization_products(organization, grants).get("products", []),
            manager.get_organization_limits(organization, grants).get("results", []),
            manager.get_organization_subscription(organization, grants),
        )
        data = request.validated_data
        products_replaced = data.get("products_replaced")
        flag_needs = data.get("flag_needs")
        result = estimate(
            EstimateRequest(
                products_replaced=tuple(products_replaced) if products_replaced else None,
                option=data.get("option"),
                events_per_month=data.get("events_per_month"),
                recordings_per_month=data.get("recordings_per_month"),
                feature_flag_requests_per_month=data.get("feature_flag_requests_per_month"),
                retention_months=data.get("retention_months"),
                engineer_cost_per_year_usd=data.get("engineer_cost_per_year_usd"),
                engineer_location=data.get("engineer_location"),
                engineer_country=data.get("engineer_country"),
                build_engineer_months=data.get("build_engineer_months"),
                maintenance_fte=data.get("maintenance_fte"),
                infra_monthly_usd=data.get("infra_monthly_usd"),
                storage_monthly_usd=data.get("storage_monthly_usd"),
                replay_search=data.get("replay_search"),
                mobile_platforms=data.get("mobile_platforms"),
                flag_needs=tuple(flag_needs) if flag_needs else None,
                sampling_rate=data.get("sampling_rate"),
                drop_events_share=data.get("drop_events_share"),
                events_share_replaced=data.get("events_share_replaced"),
                person_processing=data.get("person_processing"),
                person_processing_extra_fte=data.get("person_processing_extra_fte"),
                person_processing_extra_build_months=data.get("person_processing_extra_build_months"),
                person_processing_compute_factor=data.get("person_processing_compute_factor"),
                prepaid_credit_discount=data.get("prepaid_credit_discount"),
            ),
            billing,
        )
        payload = dataclasses.asdict(result)
        self._report_self_build_cost(request, organization, data, result, payload)
        return Response(payload)

    def _report_self_build_cost(
        self,
        request: Request,
        organization: Organization,
        data: dict[str, Any],
        result: Estimate,
        payload: dict[str, Any],
    ) -> None:
        """One event per estimate, so a funnel can run from the guide being read (`skill invoked`) to
        the estimate to what the organization did next. Names stay stable: dashboards depend on them."""
        # The route names no project, so the project is the caller's current one when it belongs to this
        # organization. report_user_action falls back to the current team when given none, which could be
        # another organization's, so a team from this organization is always passed.
        current_team = request.user.current_team if isinstance(request.user, User) else None
        team = current_team if current_team and current_team.organization_id == organization.id else None
        report_user_action(
            request.user,
            SELF_BUILD_COST_EVENT,
            {
                "organization_id": str(organization.id),
                "project_id": team.id if team else None,
                # The agent's stated intent is left out because only the MCP server redacts personal data from it.
                # These ids join this event to the server's tool-call events, which carry the redacted intent.
                "mcp_session_id": sanitize_header_value(request.headers.get("X-Posthog-Mcp-Session-Id")),
                "mcp_conversation_id": sanitize_header_value(request.headers.get("X-Posthog-Mcp-Conversation-Id")),
                "model_version": result.model_version,
                "option": result.option,
                "products_replaced": list(result.products_replaced),
                "inputs_supplied": data,
                "inputs_resolved": {i["name"]: i["value"] for i in payload["inputs"]},
                "defaulted_inputs": result.defaulted_inputs,
                "org_sourced_inputs": result.org_sourced_inputs,
                "agent_supplied_inputs": result.agent_supplied_inputs,
                "engineer_location": result.self_build.engineer_location,
                "engineer_cost_basis": result.self_build.engineer_cost_basis,
                "engineer_cost_per_year_usd": dataclasses.asdict(result.self_build.engineer_cost_per_year_usd),
                "self_build_one_time_usd": dataclasses.asdict(result.self_build.one_time_usd),
                "self_build_yearly_usd": dataclasses.asdict(result.self_build.yearly_usd),
                "self_build_total_over_horizon_usd": dataclasses.asdict(result.self_build.total_over_horizon_usd),
                "posthog_monthly_usd": result.posthog_current.monthly_usd,
                "posthog_monthly_usd_after_reductions": result.posthog_after_reductions.monthly_usd,
                "monthly_left_for_engineers_usd": dataclasses.asdict(result.headcount.monthly_left_for_engineers_usd),
                "headcount_to_beat_current_bill": dataclasses.asdict(result.headcount.headcount_to_beat_current_bill),
                "headcount_to_beat_reduced_bill": dataclasses.asdict(result.headcount.headcount_to_beat_reduced_bill),
                "typical_headcount_for_volume": result.headcount.typical_headcount_for_volume,
                "team_headcount_estimate": result.headcount.team_headcount_estimate,
                "reductions": {
                    r["key"]: {"status": r["status"], "monthly_saving_usd": r["monthly_saving_usd"]}
                    for r in payload["reductions"]
                },
                "outputs": {
                    key: payload[key]
                    for key in ("self_build", "posthog_current", "posthog_after_reductions", "headcount")
                },
            },
            organization=organization,
            team=team or Team.objects.filter(organization=organization).order_by("id").first(),
            request=request,
        )

    @extend_schema(
        operation_id="billing_usage_summary_retrieve",
        summary="Get usage so far this billing period",
        responses={200: OpenApiResponse(response=BillingUsageSummarySerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage")
    def usage(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        # An organization total against an organization limit, so it is not clipped to a caller's
        # projects. Usage read reads the same numbers per project through the timeseries.
        self._require(grants, BillingEntitlement.FULL_ACCESS, whole_organization=True)
        data = self._manager().get_organization_usage(organization, grants)
        organization_usage = organization.usage or {}
        usage_summary = []
        for entry in data.get("usage_summary", []):
            own = organization_usage.get(entry["usage_key"])
            own = own if isinstance(own, dict) else {}
            usage_summary.append(
                {
                    **entry,
                    "todays_usage": own.get("todays_usage"),
                    "quota_limited_until": _iso(own.get("quota_limited_until")),
                    "quota_limiting_suspended_until": _iso(own.get("quota_limiting_suspended_until")),
                }
            )
        return Response(
            {
                "billing_period": _billing_period(data.get("billing_period")),
                "usage_reported_through": data.get("usage_reported_through"),
                "usage_summary": usage_summary,
                "products": _with_todays_usage(data.get("products", []), organization_usage),
            }
        )

    @extend_schema(
        operation_id="billing_usage_status_retrieve",
        summary="Get usage against limits, without the counts",
        responses={200: OpenApiResponse(response=BillingUsageStatusSerializer)},
    )
    @action(methods=["GET"], detail=False, url_path="usage/status")
    def usage_status(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        organization = self.organization
        grants = self._grants(request, organization)
        return Response(
            _usage_status(organization, self._manager().get_organization_usage_status(organization, grants))
        )
