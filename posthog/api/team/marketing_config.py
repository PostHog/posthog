"""Marketing analytics project settings schemas."""

import re
import math
from typing import Literal

from django.db import transaction

from drf_spectacular.utils import extend_schema_field
from pydantic import (
    RootModel as PydanticRootModel,
    ValidationError as PydanticValidationError,
)
from pydantic.json_schema import SkipJsonSchema
from rest_framework import serializers

from posthog.schema import (
    AttributionMode,
    CampaignFieldPreference,
    CohortPropertyFilter,
    ConversionGoalFilter1,
    ConversionGoalFilter2,
    ConversionGoalFilter3,
    DataWarehousePropertyFilter,
    ElementPropertyFilter,
    EventPropertyFilter,
    HogQLPropertyFilter,
    MarketingAnalyticsTargetCpa,
    PersonPropertyFilter,
    SourceMap,
)

from posthog.models import TeamMarketingAnalyticsConfig

from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin

# The filters a conversion goal can carry, rather than every filter HogQL knows about. The goal
# runtime resolves these through `property_to_expr` with an event scope, where `revenue_analytics`
# and `account_custom_property` raise and `metric_attribute` is unimplemented, and the goal editor
# only offers these six. Narrowing here follows `WebAnalyticsPropertyFilter`.
MarketingAnalyticsConversionGoalPropertyFilter = (
    EventPropertyFilter
    | PersonPropertyFilter
    | CohortPropertyFilter
    | ElementPropertyFilter
    | HogQLPropertyFilter
    | DataWarehousePropertyFilter
)


# Subclassing the canonical goal schemas rather than redeclaring their ~25 fields keeps this write
# surface from drifting when the query schema changes. The cost is that narrowing a field's type in
# a subclass is not assignment-compatible, hence the ignores below: each one marks a deliberate
# divergence from the query schema, not an oversight.
#
# `fixedProperties` stays accepted but leaves the documented schema: nothing in the marketing
# analytics runtime reads it, and advertising it costs a third of this field's generated schema.
class MarketingAnalyticsEventConversionGoal(ConversionGoalFilter1):
    """A conversion goal counted from events."""

    # `validate_conversion_goals` rejects a goal without a string name or an explicit kind, so the
    # documented schema has to require both. `conversion_goal_id` stays required like the query
    # schema: nothing here assigns one, and a goal stored without it fails to rebuild for queries.
    kind: Literal["EventsNode"]
    name: str
    properties: list[MarketingAnalyticsConversionGoalPropertyFilter] | None = None  # type: ignore[assignment]
    fixedProperties: SkipJsonSchema[list[MarketingAnalyticsConversionGoalPropertyFilter] | None] = None  # type: ignore[assignment]


class MarketingAnalyticsActionConversionGoal(ConversionGoalFilter2):
    """A conversion goal counted from an action."""

    kind: Literal["ActionsNode"]
    name: str
    properties: list[MarketingAnalyticsConversionGoalPropertyFilter] | None = None  # type: ignore[assignment]
    fixedProperties: SkipJsonSchema[list[MarketingAnalyticsConversionGoalPropertyFilter] | None] = None  # type: ignore[assignment]


class MarketingAnalyticsWarehouseConversionGoal(ConversionGoalFilter3):
    """A conversion goal counted from a data warehouse table."""

    kind: Literal["DataWarehouseNode"]
    name: str
    properties: list[MarketingAnalyticsConversionGoalPropertyFilter] | None = None  # type: ignore[assignment]
    fixedProperties: SkipJsonSchema[list[MarketingAnalyticsConversionGoalPropertyFilter] | None] = None  # type: ignore[assignment]


class MarketingAnalyticsConversionGoalList(PydanticRootModel):
    """The conversion goals configured for marketing analytics, in display order."""

    root: list[
        MarketingAnalyticsEventConversionGoal
        | MarketingAnalyticsActionConversionGoal
        | MarketingAnalyticsWarehouseConversionGoal
    ]


class MarketingAnalyticsSourceMapping(PydanticRootModel):
    """Mapping of external data source id to that source's column mapping."""

    root: dict[str, SourceMap]


class MarketingAnalyticsCampaignFieldPreferences(PydanticRootModel):
    """Mapping of integration type to the campaign field used when matching campaigns."""

    root: dict[str, CampaignFieldPreference]


class MarketingAnalyticsCampaignNameMappings(PydanticRootModel):
    """Mapping of integration type to canonical campaign name to the aliases folded into it."""

    root: dict[str, dict[str, list[str]]]


class MarketingAnalyticsCustomSourceMappings(PydanticRootModel):
    """Mapping of integration type to the custom UTM source values folded into it."""

    root: dict[str, list[str]]


class MarketingAnalyticsTargetCpaByAccount(PydanticRootModel):
    """Target CPA per Google Ads customer id."""

    root: dict[str, MarketingAnalyticsTargetCpa]


@extend_schema_field(MarketingAnalyticsTargetCpaByAccount)  # type: ignore[arg-type]
class MarketingAnalyticsTargetCpaByAccountField(serializers.JSONField):
    pass


@extend_schema_field(MarketingAnalyticsCampaignNameMappings)  # type: ignore[arg-type]
class MarketingAnalyticsCampaignNameMappingsField(serializers.JSONField):
    pass


@extend_schema_field(MarketingAnalyticsCustomSourceMappings)  # type: ignore[arg-type]
class MarketingAnalyticsCustomSourceMappingsField(serializers.JSONField):
    pass


@extend_schema_field(MarketingAnalyticsConversionGoalList)  # type: ignore[arg-type]
class MarketingAnalyticsConversionGoalsField(serializers.JSONField):
    pass


@extend_schema_field(MarketingAnalyticsSourceMapping)  # type: ignore[arg-type]
class MarketingAnalyticsSourcesMapField(serializers.JSONField):
    pass


@extend_schema_field(MarketingAnalyticsCampaignFieldPreferences)  # type: ignore[arg-type]
class MarketingAnalyticsCampaignFieldPreferencesField(serializers.JSONField):
    pass


CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _is_conversion_unit(unit: str) -> bool:
    if unit == "google:primary":
        return True
    for prefix in ("posthog:", "google:actions:"):
        if unit.startswith(prefix):
            ids = unit.removeprefix(prefix).split(",")
            return all(ids) and ids == sorted(ids)
    return False


MAX_BRAND_NAMES = 20
MAX_BRAND_NAME_LENGTH = 80


class TeamMarketingAnalyticsConfigSerializer(serializers.ModelSerializer, UserAccessControlSerializerMixin):
    sources_map = MarketingAnalyticsSourcesMapField(
        required=False,
        help_text=(
            "Column mapping per external data source, keyed by source id. Tells marketing analytics which column "
            "holds campaign, source, cost, clicks and impressions for that source."
        ),
    )
    conversion_goals = MarketingAnalyticsConversionGoalsField(
        required=False,
        help_text=(
            "Conversion goals to attribute against, in display order. Each goal points at an event, an action or a "
            "data warehouse table, and carries a schema_map describing which fields hold the UTM parameters, the "
            "timestamp and the distinct id. Replaces the whole list on write."
        ),
    )
    attribution_window_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=90,
        help_text="How many days back a touchpoint can be credited for a conversion. Between 1 and 90.",
    )
    # nosemgrep: choices-need-a-class -- an existing list, moved here unchanged from posthog/api/team.py
    attribution_mode = serializers.ChoiceField(
        choices=[(mode.value, mode.value.replace("_", " ").title()) for mode in AttributionMode],
        required=False,
        help_text="How credit is split across touchpoints when a person saw several campaigns before converting.",
    )
    filter_test_accounts = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether marketing analytics drops traffic matching the project's test-account filters. Off by default."
        ),
    )
    campaign_name_mappings = MarketingAnalyticsCampaignNameMappingsField(
        required=False,
        help_text=(
            "Manual campaign name aliases, keyed by integration type then by canonical campaign name, with the list "
            "of names that should be folded into it. Applied before automatic matching."
        ),
    )
    custom_source_mappings = MarketingAnalyticsCustomSourceMappingsField(
        required=False,
        help_text=(
            "Custom UTM source values to fold into an integration, keyed by integration type. A UTM source can only "
            "belong to one integration."
        ),
    )
    campaign_field_preferences = MarketingAnalyticsCampaignFieldPreferencesField(
        required=False,
        help_text=(
            "Which field to match campaigns on per integration type, campaign_name or campaign_id. Manual mappings "
            "in campaign_name_mappings still take precedence."
        ),
    )
    brand_names = serializers.ListField(
        child=serializers.CharField(max_length=MAX_BRAND_NAME_LENGTH),
        required=False,
        allow_null=True,
        max_length=MAX_BRAND_NAMES,
        help_text=(
            "Brand names that marketing recommendations treat as brand searches, replacing the brand read from the "
            "Search Console domain. Null uses the domain. An empty list leaves only searches that behave like brand "
            "searches. Matched as whole words, joined or not, ignoring case, accents and punctuation."
        ),
    )

    target_cpa_by_account = MarketingAnalyticsTargetCpaByAccountField(
        required=False,
        allow_null=True,
        help_text=(
            "Target CPA per Google Ads customer id (digits only), used by marketing recommendations for campaigns "
            "without a usable target CPA in Google Ads. Each entry carries the account currency and the conversions "
            "it counts, as `posthog:<goal ids>`, `google:primary` or `google:actions:<action ids>` with ids sorted "
            "and comma-separated; a target saved for other conversions or another currency is not used. Replaces the "
            "whole map on write. Null removes every target."
        ),
    )

    class Meta:
        model = TeamMarketingAnalyticsConfig
        fields = [
            "sources_map",
            "conversion_goals",
            "attribution_window_days",
            "attribution_mode",
            "filter_test_accounts",
            "campaign_name_mappings",
            "custom_source_mappings",
            "campaign_field_preferences",
            "brand_names",
            "target_cpa_by_account",
        ]

    def validate_target_cpa_by_account(self, value: object) -> dict[str, dict[str, object]] | None:
        if value is None:
            return None
        try:
            targets = MarketingAnalyticsTargetCpaByAccount.model_validate(value).root
        except PydanticValidationError as error:
            raise serializers.ValidationError(str(error)) from error
        for customer_id, target in targets.items():
            if not customer_id.isdigit():
                raise serializers.ValidationError(f"'{customer_id}' is not a Google Ads customer id.")
            if not math.isfinite(target.value) or target.value <= 0:
                raise serializers.ValidationError(f"The target CPA for {customer_id} must be a number greater than 0.")
            if target.currency and not CURRENCY_CODE.fullmatch(target.currency):
                raise serializers.ValidationError(f"'{target.currency}' is not a 3-letter uppercase currency code.")
            if not _is_conversion_unit(target.conversionUnit):
                raise serializers.ValidationError(
                    f"'{target.conversionUnit}' is not google:primary, or posthog: or google:actions: followed by "
                    "sorted, comma-separated ids."
                )
        return {customer_id: target.model_dump() for customer_id, target in targets.items()}

    def validate_brand_names(self, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        names: dict[str, str] = {}
        for name in value:
            names.setdefault(name.casefold(), name)
        return list(names.values())

    def to_internal_value(self, data):
        internal_value = super().to_internal_value(data)
        if "sources_map" in internal_value:
            internal_value["_sources_map"] = internal_value["sources_map"]
        if "conversion_goals" in internal_value:
            internal_value["_conversion_goals"] = internal_value["conversion_goals"]
        if "campaign_name_mappings" in internal_value:
            internal_value["_campaign_name_mappings"] = internal_value["campaign_name_mappings"]
        if "custom_source_mappings" in internal_value:
            internal_value["_custom_source_mappings"] = internal_value["custom_source_mappings"]
        if "campaign_field_preferences" in internal_value:
            internal_value["_campaign_field_preferences"] = internal_value["campaign_field_preferences"]
        return internal_value

    @transaction.atomic
    def update(self, instance, validated_data):
        instance.refresh_from_db(from_queryset=TeamMarketingAnalyticsConfig.objects.select_for_update())
        # Handle sources_map with partial updates
        if "sources_map" in validated_data:
            new_sources_map = validated_data["sources_map"]

            # For each source in the new data, update it individually
            for source_id, field_mapping in new_sources_map.items():
                if field_mapping is None:
                    # If None is passed, remove the source entirely
                    instance.remove_source_mapping(source_id)
                else:
                    # Update the source mapping (this preserves other sources)
                    instance.update_source_mapping(source_id, field_mapping)

        if "conversion_goals" in validated_data:
            instance.conversion_goals = validated_data["conversion_goals"]

        # Handle attribution settings
        if "attribution_window_days" in validated_data:
            instance.attribution_window_days = validated_data["attribution_window_days"]

        if "attribution_mode" in validated_data:
            instance.attribution_mode = validated_data["attribution_mode"]

        if "filter_test_accounts" in validated_data:
            instance.filter_test_accounts = validated_data["filter_test_accounts"]

        if "campaign_name_mappings" in validated_data:
            instance.campaign_name_mappings = validated_data["campaign_name_mappings"]

        if "custom_source_mappings" in validated_data:
            instance.custom_source_mappings = validated_data["custom_source_mappings"]

        if "campaign_field_preferences" in validated_data:
            instance.campaign_field_preferences = validated_data["campaign_field_preferences"]

        if "brand_names" in validated_data:
            instance.brand_names = validated_data["brand_names"]

        if "target_cpa_by_account" in validated_data:
            instance.target_cpa_by_account = validated_data["target_cpa_by_account"]

        instance.save()
        return instance
