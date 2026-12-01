# Meta Ads Marketing Source Adapter

from datetime import UTC, datetime, timedelta
from typing import cast

from posthog.schema import MarketingAnalyticsDrillDownLevel, NativeMarketingSource

from posthog.hogql import ast
from posthog.hogql.placeholders import replace_placeholders

from products.warehouse_sources.backend.facade.models import DataWarehouseTable

from ..constants import INTEGRATION_DEFAULT_SOURCES, INTEGRATION_PRIMARY_SOURCE, META_CONVERSION_ACTION_TYPES
from .base import MarketingSourceAdapter, MetaAdsConfig, ValidationResult

# Use centralized conversion action types from constants
# Priority: omni (deduplicated) > fallback/aggregated (deduplicated by Meta) > specific (channel breakdowns)
META_OMNI_ACTION_TYPES = META_CONVERSION_ACTION_TYPES["omni"]
META_FALLBACK_ACTION_TYPES = META_CONVERSION_ACTION_TYPES["fallback"]
META_SPECIFIC_ACTION_TYPES = META_CONVERSION_ACTION_TYPES["specific"]

# `actions` reports every custom pixel event under one `offsite_conversion.fb_pixel_custom` total.
# Only `conversions` breaks that total down by event name, with this prefix.
META_CUSTOM_PIXEL_EVENT_ACTION_TYPE_PREFIX = "offsite_conversion.fb_pixel_custom."
META_ADSET_OPTIMIZED_CONVERSIONS_ALIAS = "meta_adset_optimized_conversions"
_ADSET_LEVELS = (MarketingAnalyticsDrillDownLevel.AD_GROUP, MarketingAnalyticsDrillDownLevel.AD)
_UNBOUNDED_WINDOW = (datetime(1970, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))


class MetaAdsAdapter(MarketingSourceAdapter[MetaAdsConfig]):
    """
    Adapter for Meta Ads native marketing data.
    Expects config with:
    - campaign_table + stats_table: always required
    - adset_table + adset_stats_table: optional; needed for AD_GROUP drill-down
    - ad_table + ad_stats_table: optional; needed for AD drill-down

    All FROM/JOIN/WHERE/GROUP BY plumbing comes from MarketingSourceAdapter — this
    adapter only customizes the cost/conversion field expressions (Meta encodes
    conversions as JSON arrays in `actions` / `action_values`).
    """

    _source_type = NativeMarketingSource.META_ADS

    # Hierarchy column metadata — Meta uses "id" / "name" on entity tables and
    # "<entity>_id" on stats tables.
    _stats_date_column = "date_stop"
    _campaign_pk_column = "id"
    _campaign_name_column = "name"
    _campaign_stats_fk_column = "campaign_id"
    _adset_pk_column = "id"
    _adset_name_column = "name"
    _adset_campaign_fk_column = "campaign_id"
    _adset_stats_fk_column = "adset_id"
    _ad_pk_column = "id"
    _ad_name_column = "name"
    _ad_adset_fk_column = "adset_id"
    _ad_campaign_fk_column = "campaign_id"
    _ad_stats_fk_column = "ad_id"

    @classmethod
    def get_source_identifier_mapping(cls) -> dict[str, list[str]]:
        """Meta Ads campaigns typically use 'meta' as the UTM source"""
        primary = INTEGRATION_PRIMARY_SOURCE[cls._source_type]
        sources = INTEGRATION_DEFAULT_SOURCES[cls._source_type]
        return {primary: list(sources)}

    def get_source_type(self) -> str:
        """Return unique identifier for this source type"""
        return "MetaAds"

    def validate(self) -> ValidationResult:
        """Validate Meta Ads tables and required fields"""
        errors: list[str] = []

        try:
            # Check for expected table name patterns
            if self.config.campaign_table.name and "campaigns" not in self.config.campaign_table.name.lower():
                errors.append(f"Campaign table name '{self.config.campaign_table.name}' doesn't contain 'campaigns'")
            if self.config.stats_table.name and "campaign_stats" not in self.config.stats_table.name.lower():
                errors.append(f"Stats table name '{self.config.stats_table.name}' doesn't contain 'campaign_stats'")

            is_valid = len(errors) == 0
            self._log_validation_errors(errors)

            return ValidationResult(is_valid=is_valid, errors=errors)

        except Exception as e:
            error_msg = f"Validation error: {str(e)}"
            self.logger.exception("Meta Ads validation failed", error=error_msg)
            return ValidationResult(is_valid=False, errors=[error_msg])

    def _get_impressions_field(self) -> ast.Expr:
        stats_table_name = self._level_tables().stats_table.name
        field_as_float = ast.Call(
            name="ifNull",
            args=[
                ast.Call(name="toFloat", args=[ast.Field(chain=[stats_table_name, "impressions"])]),
                ast.Constant(value=0),
            ],
        )
        sum = ast.Call(name="SUM", args=[field_as_float])
        return ast.Call(name="toFloat", args=[sum])

    def _get_clicks_field(self) -> ast.Expr:
        stats_table_name = self._level_tables().stats_table.name
        field_as_float = ast.Call(
            name="ifNull",
            args=[
                ast.Call(name="toFloat", args=[ast.Field(chain=[stats_table_name, "clicks"])]),
                ast.Constant(value=0),
            ],
        )
        sum = ast.Call(name="SUM", args=[field_as_float])
        return ast.Call(name="toFloat", args=[sum])

    def _get_cost_field(self) -> ast.Expr:
        # Meta's campaign / adset / ad stats schemas all expose `account_currency` (see
        # meta_ads/schemas.py), so conversion applies at every drill-down level. The
        # uncoverted fallback only fires for stale tables predating the schema field.
        stats_table = self._level_tables().stats_table
        stats_table_name = stats_table.name

        spend_field = ast.Field(chain=[stats_table_name, "spend"])
        spend_float = ast.Call(
            name="ifNull",
            args=[ast.Call(name="toFloat", args=[spend_field]), ast.Constant(value=0)],
        )

        converted = self._apply_currency_conversion(stats_table, stats_table_name, "account_currency", spend_float)
        if converted:
            return ast.Call(name="SUM", args=[converted])

        return ast.Call(name="SUM", args=[spend_float])

    def _build_action_type_filter(self, action_types: list[str]) -> ast.Expr:
        """Build filter condition for specified action types"""
        return ast.Or(
            exprs=[
                ast.CompareOperation(
                    left=ast.Call(
                        name="JSONExtractString", args=[ast.Field(chain=["x"]), ast.Constant(value="action_type")]
                    ),
                    op=ast.CompareOperationOp.Eq,
                    right=ast.Constant(value=action_type),
                )
                for action_type in action_types
            ]
        )

    def _build_array_sum_for_action_types(self, json_array_expr: ast.Expr, action_types: list[str]) -> ast.Expr:
        """Build arraySum expression for specified action types"""
        return self._build_array_sum(json_array_expr, self._build_action_type_filter(action_types))

    def _build_array_sum(self, json_array_expr: ast.Expr, action_filter: ast.Expr) -> ast.Expr:
        return ast.Call(
            name="arraySum",
            args=[
                ast.Lambda(
                    args=["x"],
                    expr=ast.Call(
                        name="JSONExtractFloat",
                        args=[ast.Field(chain=["x"]), ast.Constant(value="value")],
                    ),
                ),
                ast.Call(
                    name="arrayFilter",
                    args=[
                        ast.Lambda(args=["x"], expr=action_filter),
                        ast.Call(name="JSONExtractArrayRaw", args=[json_array_expr]),
                    ],
                ),
            ],
        )

    def _adset_table_with_promoted_object(self) -> DataWarehouseTable | None:
        adset_table = self.config.adset_table
        if adset_table is not None and self._table_has_column(adset_table, "promoted_object"):
            return adset_table
        return None

    def _adset_stats_table_with_conversion_columns(self) -> DataWarehouseTable | None:
        adset_stats_table = self.config.adset_stats_table
        if (
            adset_stats_table is not None
            and self._table_has_column(adset_stats_table, "actions")
            and self._table_has_column(adset_stats_table, "conversions")
        ):
            return adset_stats_table
        return None

    def _reads_adset_optimized_conversions_per_campaign(self) -> bool:
        return (
            self.context.drill_down_level not in _ADSET_LEVELS
            and self._adset_table_with_promoted_object() is not None
            and self._adset_stats_table_with_conversion_columns() is not None
        )

    def _cost_source_tables(self) -> list[DataWarehouseTable]:
        tables = super()._cost_source_tables()
        adset_stats_table = self._adset_stats_table_with_conversion_columns()
        if adset_stats_table is not None and self._reads_adset_optimized_conversions_per_campaign():
            tables.append(adset_stats_table)
        return tables

    def build_query(self) -> ast.SelectQuery | None:
        query = super().build_query()
        if query is None or not self._reads_adset_optimized_conversions_per_campaign():
            return query
        return cast(ast.SelectQuery, replace_placeholders(query, self._read_time_adset_stats_window()))

    def _read_time_adset_stats_window(self) -> dict[str, ast.Expr]:
        # The subquery over adset_stats is bounded by the same time_window placeholders as a
        # materialization job. A live read binds them to the requested range, widened by a day on
        # each side because that range is in the team's timezone and the bound is in UTC. Extra
        # days cost nothing in results: the join on (campaign, day) drops days the outer WHERE removed.
        if self.context.date_range is None:
            window_min, window_max = _UNBOUNDED_WINDOW
        else:
            window_min = self.context.date_range.date_from() - timedelta(days=1)
            window_max = self.context.date_range.date_to() + timedelta(days=1)
        return {"time_window_min": ast.Constant(value=window_min), "time_window_max": ast.Constant(value=window_max)}

    @staticmethod
    def _optimized_custom_event(adset_table_name: str) -> ast.Expr:
        return ast.Call(
            name="JSONExtractString",
            args=[
                ast.Call(
                    name="coalesce",
                    args=[ast.Field(chain=[adset_table_name, "promoted_object"]), ast.Constant(value="{}")],
                ),
                ast.Constant(value="custom_event_str"),
            ],
        )

    @classmethod
    def _optimized_custom_event_action_type(cls, adset_table_name: str) -> ast.Expr:
        return ast.Call(
            name="concat",
            args=[
                ast.Constant(value=META_CUSTOM_PIXEL_EVENT_ACTION_TYPE_PREFIX),
                cls._optimized_custom_event(adset_table_name),
            ],
        )

    def _build_optimized_event_sum(self, stats_table_name: str, adset_table_name: str) -> ast.Expr:
        action_type = ast.Call(
            name="JSONExtractString", args=[ast.Field(chain=["x"]), ast.Constant(value="action_type")]
        )
        conversions = ast.Call(
            name="coalesce", args=[ast.Field(chain=[stats_table_name, "conversions"]), ast.Constant(value="[]")]
        )
        return self._build_array_sum(
            conversions,
            ast.And(
                exprs=[
                    ast.Call(name="notEmpty", args=[self._optimized_custom_event(adset_table_name)]),
                    ast.CompareOperation(
                        left=action_type,
                        op=ast.CompareOperationOp.Eq,
                        right=self._optimized_custom_event_action_type(adset_table_name),
                    ),
                ]
            ),
        )

    def _build_adset_optimized_conversions_per_campaign_day(
        self, adset_table: DataWarehouseTable, adset_stats_table: DataWarehouseTable
    ) -> ast.SelectQuery:
        adsets = adset_table.name
        stats = adset_stats_table.name
        campaign_id = ast.Call(name="toString", args=[ast.Field(chain=[adsets, self._adset_campaign_fk_column])])
        day = ast.Call(name="toDate", args=[ast.Field(chain=[stats, self._stats_date_column])])
        standard_conversions = self._build_array_sum_for_action_types(
            ast.Call(name="coalesce", args=[ast.Field(chain=[stats, "actions"]), ast.Constant(value="[]")]),
            [*META_OMNI_ACTION_TYPES, *META_FALLBACK_ACTION_TYPES, *META_SPECIFIC_ACTION_TYPES],
        )
        # An ad set row falls through to its optimized event only when it has no standard
        # conversions, so the campaign adds exactly the rows its ad sets count in that tier.
        optimized_conversions = ast.Call(
            name="if",
            args=[
                ast.CompareOperation(
                    left=standard_conversions, op=ast.CompareOperationOp.Eq, right=ast.Constant(value=0)
                ),
                self._build_optimized_event_sum(stats, adsets),
                ast.Constant(value=0),
            ],
        )
        return ast.SelectQuery(
            select=[
                ast.Alias(alias="campaign_id", expr=campaign_id),
                ast.Alias(alias="day", expr=day),
                ast.Alias(alias="conversions", expr=ast.Call(name="SUM", args=[optimized_conversions])),
            ],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=[stats]),
                next_join=ast.JoinExpr(
                    table=ast.Field(chain=[adsets]),
                    join_type="INNER JOIN",
                    constraint=ast.JoinConstraint(
                        expr=ast.CompareOperation(
                            left=ast.Call(
                                name="toString", args=[ast.Field(chain=[stats, self._adset_stats_fk_column])]
                            ),
                            op=ast.CompareOperationOp.Eq,
                            right=ast.Call(name="toString", args=[ast.Field(chain=[adsets, self._adset_pk_column])]),
                        ),
                        constraint_type="ON",
                    ),
                ),
            ),
            where=ast.And(
                exprs=[
                    ast.Call(name="notEmpty", args=[self._optimized_custom_event(adsets)]),
                    self._materialization_date_where(stats),
                ]
            ),
            group_by=[campaign_id, day],
        )

    def _get_from(self) -> ast.JoinExpr:
        from_expr = super()._get_from()
        adset_table = self._adset_table_with_promoted_object()
        adset_stats_table = self._adset_stats_table_with_conversion_columns()
        if (
            adset_table is None
            or adset_stats_table is None
            or not self._reads_adset_optimized_conversions_per_campaign()
        ):
            return from_expr

        last_join = from_expr
        while last_join.next_join is not None:
            last_join = last_join.next_join
        stats_table_name = self.config.stats_table.name
        last_join.next_join = ast.JoinExpr(
            table=self._build_adset_optimized_conversions_per_campaign_day(adset_table, adset_stats_table),
            alias=META_ADSET_OPTIMIZED_CONVERSIONS_ALIAS,
            join_type="LEFT JOIN",
            constraint=ast.JoinConstraint(
                expr=ast.And(
                    exprs=[
                        ast.CompareOperation(
                            left=ast.Call(
                                name="toString",
                                args=[ast.Field(chain=[self.config.campaign_table.name, self._campaign_pk_column])],
                            ),
                            op=ast.CompareOperationOp.Eq,
                            right=ast.Field(chain=[META_ADSET_OPTIMIZED_CONVERSIONS_ALIAS, "campaign_id"]),
                        ),
                        ast.CompareOperation(
                            left=ast.Call(
                                name="toDate", args=[ast.Field(chain=[stats_table_name, self._stats_date_column])]
                            ),
                            op=ast.CompareOperationOp.Eq,
                            right=ast.Field(chain=[META_ADSET_OPTIMIZED_CONVERSIONS_ALIAS, "day"]),
                        ),
                    ]
                ),
                constraint_type="ON",
            ),
        )
        return from_expr

    def _build_actions_conversion_sum(
        self, column_name: str, apply_currency: bool = False, count_optimized_custom_event: bool = False
    ) -> ast.Expr:
        """Build a SUM over conversion action types from a JSON array column.

        Uses a tiered priority to avoid double counting when users have both
        pixel and server-side (CAPI) events configured:
        1. Omni types (omni_lead, omni_purchase) — fully deduplicated by Meta
        2. Aggregated types (lead, purchase) — already deduplicated across channels
        3. Specific types (offsite_conversion.fb_pixel_lead) — channel-specific breakdowns
        4. With `count_optimized_custom_event`, the custom pixel event that the ad set optimizes for.
           An ad set or ad row counts only that event. A campaign row adds the optimized event of
           each ad set row that has no standard conversions. Other custom action types stay out
           because they overlap: a custom conversion built on a custom event repeats the count of
           that event.

        Previously, tiers 2 and 3 were combined into a single fallback, causing
        double counting (e.g. lead=2 + offsite_conversion.fb_pixel_lead=2 = 4 instead of 2).

        Returns 0 if the column doesn't exist in the table.
        """
        stats_table = self._level_tables().stats_table
        stats_table_name = stats_table.name

        if not self._table_has_column(stats_table, column_name):
            return ast.Constant(value=0)

        field = ast.Field(chain=[stats_table_name, column_name])
        field_non_null = ast.Call(name="coalesce", args=[field, ast.Constant(value="[]")])

        omni_sum = self._build_array_sum_for_action_types(field_non_null, META_OMNI_ACTION_TYPES)
        fallback_sum = self._build_array_sum_for_action_types(field_non_null, META_FALLBACK_ACTION_TYPES)
        specific_sum = self._build_array_sum_for_action_types(field_non_null, META_SPECIFIC_ACTION_TYPES)

        adset_table = self._adset_table_with_promoted_object()
        optimized_sum: ast.Expr | None = None
        if (
            count_optimized_custom_event
            and adset_table is not None
            and self.context.drill_down_level in _ADSET_LEVELS
            and self._table_has_column(stats_table, "conversions")
        ):
            optimized_sum = self._build_optimized_event_sum(stats_table_name, adset_table.name)
        if optimized_sum is not None:
            specific_sum = ast.Call(
                name="if",
                args=[
                    ast.CompareOperation(left=specific_sum, op=ast.CompareOperationOp.Gt, right=ast.Constant(value=0)),
                    specific_sum,
                    optimized_sum,
                ],
            )

        # Tier priority: omni > aggregated > specific > optimized custom event
        # if omni > 0 then omni
        # else if aggregated > 0 then aggregated
        # else specific, which falls through to the optimized custom event when it is 0
        array_sum: ast.Expr = ast.Call(
            name="if",
            args=[
                ast.CompareOperation(
                    left=omni_sum,
                    op=ast.CompareOperationOp.Gt,
                    right=ast.Constant(value=0),
                ),
                omni_sum,
                ast.Call(
                    name="if",
                    args=[
                        ast.CompareOperation(
                            left=fallback_sum,
                            op=ast.CompareOperationOp.Gt,
                            right=ast.Constant(value=0),
                        ),
                        fallback_sum,
                        specific_sum,
                    ],
                ),
            ],
        )
        if count_optimized_custom_event and self._reads_adset_optimized_conversions_per_campaign():
            array_sum = ast.ArithmeticOperation(
                left=array_sum,
                op=ast.ArithmeticOperationOp.Add,
                right=ast.Call(
                    name="coalesce",
                    args=[
                        ast.Field(chain=[META_ADSET_OPTIMIZED_CONVERSIONS_ALIAS, "conversions"]),
                        ast.Constant(value=0),
                    ],
                ),
            )

        if apply_currency:
            converted = self._apply_currency_conversion(stats_table, stats_table_name, "account_currency", array_sum)
            if converted:
                return ast.Call(name="SUM", args=[converted])

        return ast.Call(name="toFloat", args=[ast.Call(name="SUM", args=[array_sum])])

    def _get_reported_conversion_field(self) -> ast.Expr:
        return self._build_actions_conversion_sum("actions", count_optimized_custom_event=True)

    def _get_reported_conversion_value_field(self) -> ast.Expr:
        return self._build_actions_conversion_sum("action_values", apply_currency=True)
