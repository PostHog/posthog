from decimal import Decimal
from typing import Any

import pytest

from posthog.billing.self_build_cost import (
    PERSON_PROCESSING_CAVEAT,
    BySalary,
    Estimate,
    EstimateRequest,
    OrgBilling,
    PriceTier,
    ResolvedInput,
    estimate,
    org_billing_from_payloads,
    tiered_cost,
)

# A made-up schedule: the first million free, then two paid tiers.
TIERS: list[dict[str, Any]] = [
    {"flat_amount_usd": "0", "unit_amount_usd": "0", "up_to": 1_000_000},
    {"flat_amount_usd": "0", "unit_amount_usd": "0.0001", "up_to": 2_000_000},
    {"flat_amount_usd": "0", "unit_amount_usd": "0.00005", "up_to": None},
]


def _billing(
    *,
    events: int | None = 100_000_000,
    events_amount: str = "10000",
    identified_amount: str | None = None,
    limit_usd: int | None = None,
    with_limit_amount: str | None = None,
    total_after_discount: str | None = None,
) -> OrgBilling:
    addons = []
    if identified_amount is not None:
        addons.append(
            {"key": "enhanced_persons", "projected_usage": 40_000_000, "projected_amount_usd": identified_amount}
        )
    total = sum(float(a) for a in [events_amount, identified_amount] if a is not None)
    forecast = {
        "products": [
            {
                "key": "product_analytics",
                "projected_usage": events,
                "projected_amount_usd": events_amount,
                "projected_amount_usd_with_limit": with_limit_amount,
                "addons": addons,
            }
        ],
        "projected_total_amount_usd": str(total),
        "projected_total_amount_usd_after_discount": total_after_discount or str(total),
    }
    products = [{"key": "product_analytics", "tiers": TIERS, "addons": [{"key": "enhanced_persons", "tiers": None}]}]
    limits = [{"key": "product_analytics", "limit_usd": limit_usd}] if limit_usd is not None else []
    return org_billing_from_payloads(forecast, products, limits)


def _input(result: Estimate, name: str) -> ResolvedInput:
    return next(i for i in result.inputs if i.name == name)


def test_tiered_cost_walks_the_schedule() -> None:
    tiers = [PriceTier(unit_amount_usd=Decimal(t["unit_amount_usd"]), up_to=t["up_to"]) for t in TIERS]
    # 1M free, 1M at 0.0001, 1M at 0.00005.
    assert tiered_cost(3_000_000, tiers) == pytest.approx(150.0)
    assert tiered_cost(500_000, tiers) == 0


def test_events_build_at_a_table_row_matches_the_hand_worked_ledger() -> None:
    result = estimate(EstimateRequest(), _billing())

    # 100M events: 1 FTE, the middle of 6-12 engineer-months, $1,400 a month infra. Engineers between the
    # lowest-cost row's middle ($60k) and the US $250k default, as the guide says when the location is unknown.
    assert result.self_build.engineer_cost_per_year_usd == BySalary(
        min_location_salary=60_000, max_location_salary=250_000
    )
    assert (result.self_build.build_engineer_months, result.self_build.maintenance_fte) == (9, 1)
    assert result.self_build.one_time_usd == BySalary(min_location_salary=45_000, max_location_salary=187_500)
    assert result.self_build.yearly_usd == BySalary(min_location_salary=76_800, max_location_salary=266_800)
    assert result.self_build.total_over_horizon_usd == BySalary(
        min_location_salary=45_000 + 3 * 76_800, max_location_salary=187_500 + 3 * 266_800
    )
    assert result.posthog_current.monthly_usd == 10_000
    assert result.posthog_current.total_over_horizon_usd == 360_000

    # 10,000 - 1,400 - 187,500 / 36 is left for engineers at $250k, which pays for 3,391.67 / (250,000 / 12) = 0.163.
    assert result.headcount.monthly_left_for_engineers_usd == BySalary(
        min_location_salary=7_350, max_location_salary=3_391.67
    )
    assert result.headcount.headcount_to_beat_current_bill == BySalary(
        min_location_salary=1.47, max_location_salary=0.16
    )
    assert result.headcount.headcount_to_beat_current_bill_if_build_is_free == BySalary(
        min_location_salary=1.72, max_location_salary=0.41
    )
    assert result.headcount.typical_headcount_for_volume == 1.0
    assert result.headcount.minimum_headcount_to_own_it == 0.2


@pytest.mark.parametrize(
    "events, expected_fte, expected_infra",
    [
        (5_000_000, 0.2, 600),
        (10_000_000, 0.2, 600),
        (1_000_000_000, 2.0, 4_000),
        # Halfway between 100M and 1B on a log scale.
        (316_227_766, 1.41, 2_366.43),
        # Past the last row the 1B-10B trend carries on.
        (100_000_000_000, 8.0, 56_250),
    ],
)
def test_events_staffing_and_infra_interpolate_on_a_log_scale(
    events: int, expected_fte: float, expected_infra: float
) -> None:
    result = estimate(EstimateRequest(events_per_month=events), _billing())

    assert _input(result, "maintenance_fte").value == expected_fte
    assert _input(result, "infra_monthly_usd").value == pytest.approx(expected_infra, abs=0.01)


def test_self_host_uses_the_self_host_column() -> None:
    result = estimate(EstimateRequest(option="self_host", events_per_month=1_000_000_000), _billing())

    assert _input(result, "maintenance_fte").value == 1.0
    assert _input(result, "build_engineer_months").value == 1.5


def test_team_headcount_estimate_sits_beside_the_typical_headcount() -> None:
    result = estimate(
        EstimateRequest(maintenance_fte=0.1, build_engineer_months=0, engineer_cost_per_year_usd=250_000),
        _billing(),
    )

    assert result.headcount.team_headcount_estimate == 0.1
    assert result.headcount.typical_headcount_for_volume == 1.0
    assert result.headcount.headcount_to_beat_current_bill == BySalary(
        min_location_salary=0.41, max_location_salary=0.41
    )


def test_reductions_reprice_on_the_org_tiers_and_add_up() -> None:
    result = estimate(
        EstimateRequest(sampling_rate=0.5, drop_events_share=0.2),
        _billing(identified_amount="2000", total_after_discount="9600"),
    )
    savings = {r.key: r.monthly_saving_usd for r in result.reductions}

    # The bill is $12,000 at list and $9,600 paid, so every saving is scaled by 0.8.
    # Sampling: 100M -> 50M saves 50M x 0.00005 = $2,500 at list. Dropping 20%: 50M -> 40M saves $500.
    assert savings["sampling"] == 2_000
    assert savings["drop_unused_events"] == 400
    assert savings["person_processing_off"] == 1_600
    assert result.posthog_current.monthly_usd == 9_600
    assert result.posthog_after_reductions.monthly_usd == 9_600 - 2_000 - 400 - 1_600


def test_an_existing_billing_limit_is_reported_as_already_applied() -> None:
    result = estimate(EstimateRequest(), _billing(limit_usd=6_000))
    limit = next(r for r in result.reductions if r.key == "billing_limit")

    assert (limit.status, limit.monthly_saving_usd) == ("already_applied", 4_000)
    assert result.posthog_after_reductions.monthly_usd == 6_000


def test_missing_inputs_are_filled_and_labelled_by_where_they_came_from() -> None:
    result = estimate(EstimateRequest(engineer_location="western_northern_europe", retention_months=24), _billing())
    sources = {i.name: i.source for i in result.inputs}

    assert sources["events_per_month"] == "organization"
    assert _input(result, "events_per_month").value == 100_000_000
    assert sources["engineer_location"] == "agent"
    assert sources["retention_months"] == "agent"
    assert _input(result, "engineer_cost_per_year_usd").value == {
        "min_location_salary": 130_000,
        "max_location_salary": 180_000,
    }
    for name in ("option", "engineer_cost_per_year_usd", "maintenance_fte", "infra_monthly_usd"):
        assert sources[name] == "default", name
    assert set(result.defaulted_inputs).isdisjoint(result.agent_supplied_inputs)
    assert result.org_sourced_inputs == ["products_replaced", "events_per_month"]
    assert "maintenance_fte" in result.summary


def test_agent_values_override_the_org_and_the_defaults() -> None:
    result = estimate(EstimateRequest(events_per_month=5_000, infra_monthly_usd=100), _billing())

    assert (_input(result, "events_per_month").source, _input(result, "events_per_month").value) == ("agent", 5_000)
    assert (_input(result, "infra_monthly_usd").source, _input(result, "infra_monthly_usd").value) == ("agent", 100)


def test_no_usage_on_the_bill_falls_back_to_the_floor_and_says_so() -> None:
    result = estimate(EstimateRequest(), _billing(events=None, events_amount="0"))

    assert _input(result, "events_per_month").source == "default"
    assert _input(result, "maintenance_fte").value == 0.2
    assert result.headcount.headcount_to_beat_current_bill == BySalary(min_location_salary=0, max_location_salary=0)
    # Default infra at the 10M row plus 9 engineer-months spread over 36 months, at $60k and at $250k.
    assert result.headcount.monthly_left_for_engineers_usd == BySalary(
        min_location_salary=-1_850, max_location_salary=-5_808.33
    )
    assert "$1,850-$5,808 a month short" in result.summary


def test_analytics_estimates_always_carry_the_person_processing_caveat() -> None:
    assert PERSON_PROCESSING_CAVEAT in estimate(EstimateRequest(), _billing()).caveats


def test_replay_and_flags_count_people_only_and_add_up_for_a_build() -> None:
    billing = org_billing_from_payloads(
        {
            "products": [
                {"key": "session_replay", "projected_usage": 1_000_000, "projected_amount_usd": "3000"},
                {"key": "feature_flags", "projected_usage": 100_000_000, "projected_amount_usd": "2000"},
            ]
        },
        [],
        [],
    )
    result = estimate(
        EstimateRequest(
            products_replaced=("session_replay", "feature_flags"),
            flag_needs=("toggles", "stored_properties"),
            mobile_platforms=1,
        ),
        billing,
    )

    # Replay two-step at 1M: 1.5 FTE plus 0.4 for one mobile platform. Flags at 100M: 0.75 + 0.5.
    assert _input(result, "maintenance_fte").value == 3.15
    # One-off: 12 + 6 (mobile) for replay, 5 + 4 for flags.
    assert _input(result, "build_engineer_months").value == 27
    assert (result.self_build.maintenance_fte, result.self_build.build_engineer_months) == (3.15, 27)
    assert _input(result, "infra_monthly_usd").value == 0
    assert result.posthog_current.monthly_usd == 5_000
    assert PERSON_PROCESSING_CAVEAT not in result.caveats


def test_the_default_scope_is_every_product_with_spend_on_the_bill() -> None:
    billing = org_billing_from_payloads(
        {
            "products": [
                {"key": "product_analytics", "projected_usage": 100_000_000, "projected_amount_usd": "5000"},
                {"key": "session_replay", "projected_usage": 50_000, "projected_amount_usd": "0"},
                {"key": "mobile_replay", "projected_usage": 100_000, "projected_amount_usd": "300"},
                {"key": "feature_flags", "projected_usage": 500_000, "projected_amount_usd": "0"},
            ]
        },
        [],
        [],
    )
    result = estimate(EstimateRequest(), billing)

    assert result.products_replaced == ("product_analytics", "session_replay")
    assert _input(result, "products_replaced").source == "organization"


@pytest.mark.parametrize(
    "request_kwargs,location,location_source,min_cost,max_cost",
    [
        ({"engineer_country": "de"}, "western_northern_europe", "default", 130_000, 180_000),
        # Unknown location: the lowest-cost row's middle and the US default.
        ({"engineer_country": "ZA"}, None, "default", 60_000, 250_000),
        (
            {"engineer_country": "DE", "engineer_location": "india_southeast_asia"},
            "india_southeast_asia",
            "agent",
            40_000,
            80_000,
        ),
    ],
)
def test_engineer_country_picks_the_doc_row_and_never_guesses_one(
    request_kwargs: dict[str, Any], location: str | None, location_source: str, min_cost: float, max_cost: float
) -> None:
    result = estimate(EstimateRequest(**request_kwargs), _billing())

    assert (_input(result, "engineer_location").value, _input(result, "engineer_location").source) == (
        location,
        location_source,
    )
    assert result.self_build.engineer_cost_per_year_usd == BySalary(
        min_location_salary=min_cost, max_location_salary=max_cost
    )
