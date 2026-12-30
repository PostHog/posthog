from typing import TYPE_CHECKING

from posthog.hogql import ast
from posthog.hogql.database.models import (
    DANGEROUS_NoTeamIdCheckTable,
    DateDatabaseField,
    DecimalDatabaseField,
    FieldOrTable,
    StringDatabaseField,
)

from posthog.dataclasses import frozen
from posthog.exchange_rate_constants import EXCHANGE_RATE_DECIMAL_PRECISION

if TYPE_CHECKING:
    from posthog.schema import RevenueAnalyticsEventItem

    from posthog.models.team.team import Team


class ExchangeRateTable(DANGEROUS_NoTeamIdCheckTable):
    description: str = (
        "Daily currency-to-USD conversion rates used by revenue analytics. One row per currency per date; "
        "shared across all teams (not team-scoped)."
    )
    fields: dict[str, FieldOrTable] = {
        "currency": StringDatabaseField(
            name="currency", nullable=False, description="ISO 4217 currency code, e.g. 'EUR' or 'GBP'."
        ),
        "date": DateDatabaseField(name="date", nullable=False, description="Calendar date the rate applies to."),
        "rate": DecimalDatabaseField(
            name="rate", nullable=False, description="This currency's rate relative to USD on the given date."
        ),
    }

    def to_printed_clickhouse(self, context):
        return "exchange_rate"

    def to_printed_hogql(self):
        return "exchange_rate"


def convert_currency_call(
    amount: ast.Expr, currency_from: ast.Expr, currency_to: ast.Expr, timestamp: ast.Expr | None = None
) -> ast.Expr:
    args = [currency_from, currency_to, amount]
    if timestamp:
        args.append(timestamp)

    return ast.Call(name="convertCurrency", args=args)


# ##############################################
# Revenue from events


# Given an event config and the base config, figure out what the currency should look like
def currency_expression_for_events(team: "Team", event_config: "RevenueAnalyticsEventItem") -> ast.Expr:
    # Shouldn't happen but we need it here to make the type checker happy
    if not event_config.revenueCurrencyProperty:
        return ast.Constant(value=team.base_currency)

    if event_config.revenueCurrencyProperty.property:
        # Coerce to string first: if the chosen property resolves to a numeric column (a
        # misconfigured currency field), upper() receives a Float64 and ClickHouse raises
        # "Illegal type Float64 of argument of function upper". toString is a no-op for strings.
        return ast.Call(
            name="upper",
            args=[
                ast.Call(
                    name="toString",
                    args=[ast.Field(chain=["events", "properties", event_config.revenueCurrencyProperty.property])],
                )
            ],
        )

    if event_config.revenueCurrencyProperty.static:
        return ast.Constant(value=event_config.revenueCurrencyProperty.static.value)

    return ast.Constant(value=team.base_currency)


@frozen
class RevenueEventExprs:
    # Checks whether the event is the one we're looking for
    comparison_expr: ast.Expr
    # Converts the revenue to the base currency if needed
    value_expr: ast.Expr


def revenue_comparison_and_value_exprs_for_events(
    team: "Team",
    event_config: "RevenueAnalyticsEventItem",
    do_currency_conversion: bool = True,
    amount_expr: ast.Expr | None = None,
) -> RevenueEventExprs:
    if amount_expr is None:
        amount_expr = ast.Field(chain=["events", "properties", event_config.revenueProperty])

    # Check whether the event is the one we're looking for
    comparison_expr = ast.CompareOperation(
        left=ast.Field(chain=["event"]),
        op=ast.CompareOperationOp.Eq,
        right=ast.Constant(value=event_config.eventName),
    )

    # If there's a revenueCurrencyProperty, convert the revenue to the base currency from that property
    # Otherwise, assume we're already in the base currency
    # Also, assume that `base_currency` is USD by default, it'll be empty for most customers
    if event_config.revenueCurrencyProperty and do_currency_conversion:
        value_expr = ast.Call(
            name="if",
            args=[
                ast.Call(name="isNull", args=[currency_expression_for_events(team, event_config)]),
                ast.Call(
                    name="toDecimal",
                    args=[
                        amount_expr,
                        ast.Constant(value=EXCHANGE_RATE_DECIMAL_PRECISION),
                    ],
                ),
                convert_currency_call(
                    amount_expr,
                    currency_expression_for_events(team, event_config),
                    ast.Constant(value=team.base_currency),
                    ast.Call(name="_toDate", args=[ast.Field(chain=["events", "timestamp"])]),
                ),
            ],
        )
    else:
        value_expr = ast.Call(
            name="toDecimal",
            args=[
                amount_expr,
                ast.Constant(value=EXCHANGE_RATE_DECIMAL_PRECISION),
            ],
        )

    return RevenueEventExprs(comparison_expr=comparison_expr, value_expr=value_expr)
