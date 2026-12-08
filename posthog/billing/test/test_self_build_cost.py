from decimal import Decimal
from typing import Any

import pytest

from posthog.billing.self_build_cost import (
    ANNUAL_PLAN_CAVEAT,
    PERSON_PROCESSING_OFF_CAVEAT,
    PERSON_PROCESSING_PRICED_CAVEAT,
    PERSON_PROCESSING_SELF_HOST_CAVEAT,
    PERSON_PROCESSING_UNPRICED_CAVEAT,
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
    group_amount: str | None = None,
    pipelines_amount: str | None = None,
    limit_usd: int | None = None,
    total_after_discount: str | None = None,
    annual_plan: bool = False,
) -> OrgBilling:
    """The forecast in billing's shape: the product's amount includes its add-ons, and the total adds up the
    products only."""
    addon_amounts = {
        "enhanced_persons": identified_amount,
        "group_analytics": group_amount,
        "data_pipelines": pipelines_amount,
    }
    addons = [
        {"key": key, "projected_usage": 40_000_000, "projected_amount_usd": amount}
        for key, amount in addon_amounts.items()
        if amount is not None
    ]
    total = float(events_amount) + sum(float(a["projected_amount_usd"]) for a in addons)
    forecast = {
        "products": [
            {
                "key": "product_analytics",
                "projected_usage": events,
                "projected_amount_usd": str(total),
                "addons": addons,
            }
        ],
        "projected_total_amount_usd": str(total),
        "projected_total_amount_usd_after_discount": total_after_discount or str(total),
    }
    products = [{"key": "product_analytics", "tiers": TIERS, "addons": [{"key": "enhanced_persons", "tiers": None}]}]
    limits = [{"key": "product_analytics", "limit_usd": limit_usd}] if limit_usd is not None else []
    return org_billing_from_payloads(forecast, products, limits, {"is_annual_plan_customer": annual_plan})


def _input(result: Estimate, name: str) -> ResolvedInput:
    return next(i for i in result.inputs if i.name == name)


def test_tiered_cost_walks_the_schedule() -> None:
    tiers = [PriceTier(unit_amount_usd=Decimal(t["unit_amount_usd"]), up_to=t["up_to"]) for t in TIERS]
    # 1M free, 1M at 0.0001, 1M at 0.00005.
    assert tiered_cost(3_000_000, tiers) == pytest.approx(150.0)
    assert tiered_cost(500_000, tiers) == 0
    flat = [
        PriceTier(unit_amount_usd=Decimal(0), up_to=1_000_000),
        PriceTier(unit_amount_usd=Decimal(0), up_to=None, flat_amount_usd=Decimal(50)),
    ]
    assert (tiered_cost(1_500_000, flat), tiered_cost(500_000, flat)) == (50, 0)


def test_events_build_at_a_table_row_matches_the_hand_worked_ledger() -> None:
    result = estimate(EstimateRequest(engineer_location="india_southeast_asia"), _billing())

    # 100M events: 1 FTE, the middle of 6-12 engineer-months, $1,400 a month infra, engineers at $40k-$80k.
    assert (result.self_build.build_engineer_months, result.self_build.maintenance_fte) == (9, 1)
    assert result.self_build.one_time_usd == BySalary(min_location_salary=30_000, max_location_salary=60_000)
    assert result.self_build.yearly_usd == BySalary(min_location_salary=56_800, max_location_salary=96_800)
    assert result.self_build.total_over_horizon_usd == BySalary(
        min_location_salary=30_000 + 3 * 56_800, max_location_salary=60_000 + 3 * 96_800
    )
    assert result.posthog_current.monthly_usd == 10_000
    assert result.posthog_current.total_over_horizon_usd == 360_000

    # 10,000 - 1,400 - 60,000 / 36 is left for engineers at $80k, which pays for 6,933.33 / (80,000 / 12) = 1.04.
    assert result.headcount.monthly_left_for_engineers_usd == BySalary(
        min_location_salary=7_766.67, max_location_salary=6_933.33
    )
    assert result.headcount.headcount_to_beat_current_bill == BySalary(
        min_location_salary=2.33, max_location_salary=1.04
    )
    assert result.headcount.headcount_to_beat_current_bill_if_build_is_free == BySalary(
        min_location_salary=2.58, max_location_salary=1.29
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
    # Sampling: 100M -> 50M saves 50M x 0.00005 = $2,500 at list, and halves the untiered $2,000 identified line.
    # Dropping 20%: 50M -> 40M saves $500, and the identified line drops from $1,000 to $800.
    assert savings["sampling"] == (2_500 + 1_000) * 0.8
    assert savings["drop_unused_events"] == (500 + 200) * 0.8
    assert result.posthog_current.monthly_usd == 9_600
    assert result.posthog_after_reductions.monthly_usd == 9_600 - 2_800 - 560


@pytest.mark.parametrize(
    "billing_kwargs,saving,after",
    [
        ({}, 4_000, 6_000),
        # The limit caps events and identified events together: $12,000 down to $6,000, not $6,000 + $2,000.
        ({"identified_amount": "2000"}, 6_000, 6_000),
        # Data pipelines sit under the same limit but outside the build. The $6,000 is shared across the
        # $12,000 group, so the events line keeps half of its $10,000.
        ({"pipelines_amount": "2000"}, 5_000, 5_000),
    ],
)
def test_an_existing_billing_limit_is_reported_as_already_applied(
    billing_kwargs: dict[str, Any], saving: float, after: float
) -> None:
    result = estimate(EstimateRequest(), _billing(limit_usd=6_000, **billing_kwargs))
    limit = next(r for r in result.reductions if r.key == "billing_limit")

    assert (limit.status, limit.monthly_saving_usd) == ("already_applied", saving)
    assert result.posthog_after_reductions.monthly_usd == after


@pytest.mark.parametrize(
    "annual_plan,prepaid_credit_discount,monthly,caveat_shown",
    [
        (False, None, 8_000, False),
        # The bill shows the annual plan's usage before its credit discount, so the estimate says so.
        (True, None, 8_000, True),
        # A 25% credit discount comes on top of the 20% coupon: $10,000 x 0.8 x 0.75.
        (True, 0.25, 6_000, False),
    ],
)
def test_the_prepaid_credit_discount_lowers_the_posthog_cost(
    annual_plan: bool, prepaid_credit_discount: float | None, monthly: float, caveat_shown: bool
) -> None:
    result = estimate(
        EstimateRequest(prepaid_credit_discount=prepaid_credit_discount, sampling_rate=0.5),
        _billing(total_after_discount="8000", annual_plan=annual_plan),
    )
    sampling = next(r for r in result.reductions if r.key == "sampling")

    assert result.posthog_current.monthly_usd == monthly
    # Sampling saves 50M x 0.00005 = $2,500 at list, scaled by the same discount.
    assert sampling.monthly_saving_usd == 2_500 * monthly / 10_000
    assert (ANNUAL_PLAN_CAVEAT in result.caveats) == caveat_shown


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
    assert result.org_sourced_inputs == ["products_replaced", "events_per_month", "person_processing"]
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
    # Default infra at the 10M row plus 9 engineer-months at the US $250k spread over 36 months.
    assert result.headcount.monthly_left_for_engineers_usd == BySalary(
        min_location_salary=-5_808.33, max_location_salary=-5_808.33
    )
    assert "bill is $5,808 a month short" in result.summary


@pytest.mark.parametrize(
    "billing_kwargs,request_kwargs,infra,posthog_monthly,caveat,staffing",
    [
        # No identified events on the bill: anonymous on both sides.
        ({}, {}, 1_400, 10_000, PERSON_PROCESSING_OFF_CAVEAT, (1, 9)),
        # 40M of 100M events identified: their compute doubles and the PostHog side keeps the line.
        ({"identified_amount": "2000"}, {}, 1_960, 12_000, PERSON_PROCESSING_UNPRICED_CAVEAT, (1, 9)),
        # $5,000 of events, $2,000 identified and $1,000 of groups is an $8,000 bill.
        (
            {"events_amount": "5000", "identified_amount": "2000", "group_amount": "1000"},
            {},
            1_960,
            8_000,
            PERSON_PROCESSING_UNPRICED_CAVEAT,
            (1, 9),
        ),
        # Data pipelines are an analytics add-on that the build does not replace.
        (
            {"identified_amount": "2000", "pipelines_amount": "500"},
            {},
            1_960,
            12_000,
            PERSON_PROCESSING_UNPRICED_CAVEAT,
            (1, 9),
        ),
        # The user needs no person processing: both sides leave identified events out.
        (
            {"identified_amount": "2000", "group_amount": "1000"},
            {"person_processing": False},
            1_400,
            10_000,
            PERSON_PROCESSING_OFF_CAVEAT,
            (1, 9),
        ),
        (
            {"events_amount": "5000", "identified_amount": "2000", "group_amount": "1000"},
            {"person_processing": False},
            1_400,
            5_000,
            PERSON_PROCESSING_OFF_CAVEAT,
            (1, 9),
        ),
        (
            {"identified_amount": "2000"},
            {"person_processing_compute_factor": 1.5},
            1_680,
            12_000,
            PERSON_PROCESSING_UNPRICED_CAVEAT,
            (1, 9),
        ),
        # The user needs it but the bill shows none: every event is priced as identified.
        ({}, {"person_processing": True}, 2_800, 10_000, PERSON_PROCESSING_UNPRICED_CAVEAT, (1, 9)),
        (
            {"identified_amount": "2000"},
            {"person_processing_extra_fte": 0.5, "person_processing_extra_build_months": 3},
            1_960,
            12_000,
            PERSON_PROCESSING_PRICED_CAVEAT,
            (1.5, 12),
        ),
        # Self-hosting runs PostHog's own identity merging, so the team's extra headcount does not apply.
        (
            {"identified_amount": "2000"},
            {"option": "self_host", "person_processing_extra_fte": 0.5},
            1_960,
            12_000,
            PERSON_PROCESSING_SELF_HOST_CAVEAT,
            (0.5, 1.5),
        ),
    ],
)
def test_person_processing_prices_both_sides_alike(
    billing_kwargs: dict[str, Any],
    request_kwargs: dict[str, Any],
    infra: float,
    posthog_monthly: float,
    caveat: str,
    staffing: tuple[float, float],
) -> None:
    result = estimate(EstimateRequest(**request_kwargs), _billing(**billing_kwargs))

    assert _input(result, "infra_monthly_usd").value == pytest.approx(infra)
    assert result.posthog_current.monthly_usd == posthog_monthly
    assert caveat in result.caveats
    assert (result.self_build.maintenance_fte, result.self_build.build_engineer_months) == staffing


def test_moving_part_of_the_events_sizes_the_build_and_keeps_the_rest_on_posthog() -> None:
    billing = _billing()
    result = estimate(EstimateRequest(events_share_replaced=0.6), billing)
    sixty_million = estimate(EstimateRequest(events_per_month=60_000_000), billing)

    assert _input(result, "events_per_month").value == 100_000_000
    assert result.self_build == sixty_million.self_build
    # The 40M left behind sit on the cheaper tiers: 100M costs 5,000 and 40M costs 2,000 on them, so moving 60%
    # of events takes $3,000 off the $10,000 line and $7,000 stays.
    assert result.posthog_current.monthly_usd == 3_000
    assert result.posthog_current.kept_on_posthog_monthly_usd == 7_000
    assert "$7,000 a month on top of the build" in result.summary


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
            sampling_rate=0.5,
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
    assert result.posthog_after_reductions.lines == {"session_replay": 1_500, "feature_flags": 2_000}
    assert not {PERSON_PROCESSING_OFF_CAVEAT, PERSON_PROCESSING_UNPRICED_CAVEAT} & set(result.caveats)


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
    "request_kwargs,location,basis,min_cost,max_cost",
    [
        ({"engineer_country": "de"}, "western_northern_europe", "country", 130_000, 180_000),
        ({"engineer_country": "ZA"}, "united_states", "unknown_location", 250_000, 250_000),
        ({}, "united_states", "unknown_location", 250_000, 250_000),
        (
            {"engineer_country": "DE", "engineer_location": "india_southeast_asia"},
            "india_southeast_asia",
            "agent_location",
            40_000,
            80_000,
        ),
    ],
)
def test_engineer_location_picks_the_doc_row_and_falls_back_to_the_us(
    request_kwargs: dict[str, Any], location: str, basis: str, min_cost: float, max_cost: float
) -> None:
    result = estimate(EstimateRequest(**request_kwargs), _billing())

    assert (result.self_build.engineer_location, result.self_build.engineer_cost_basis) == (location, basis)
    assert ("location is unknown" in result.summary) == (basis == "unknown_location")
    assert result.self_build.engineer_cost_per_year_usd == BySalary(
        min_location_salary=min_cost, max_location_salary=max_cost
    )
