import json
from typing import Any

import pytest
from unittest.mock import patch

from parameterized import parameterized

from products.wizard.backend.facade.contracts import WizardSpendRange
from products.wizard.backend.logic.artifacts.program_result import InvalidProgramResultError, parse_program_result
from products.wizard.backend.logic.artifacts.spend_projection import (
    UnpriceableSpendError,
    _tiers,
    build_spend_projection,
    price_savings,
    price_usage,
)

TIERS = [
    {"unit_amount_usd": "0", "flat_amount_usd": "0", "up_to": 1000},
    {"unit_amount_usd": "0.01", "flat_amount_usd": "0", "up_to": 10000},
    {"unit_amount_usd": "0.005", "flat_amount_usd": "0", "up_to": None},
]


def _billing(**product: Any) -> dict[str, Any]:
    return {
        "projected_total_amount_usd": "140.00",
        "discount_percent": 0,
        "products": [
            {"type": "session_replay", "usage_key": "recordings", "tiers": TIERS, "projected_usage": 20000} | product
        ],
    }


def _saving(saving_id: str = "replay-sampling", *, before: int = 20000, low: int = 10000, high: int = 10000) -> dict:
    return {
        "id": saving_id,
        "title": "Record half of the sessions",
        "billing_type": "session_replay",
        "unit": "recordings",
        "before": before,
        "after": {"low": low, "high": high},
        "evidence": "Half of the recordings are under 10 seconds",
        "tradeoff": "Fewer replays for support",
        "effort": "setting",
        "fixed_in": "notebook",
    }


def _result(**fields: Any) -> bytes:
    return json.dumps(
        {"version": 1, "notebook_short_id": "abc123", "dashboard_ids": [], "insight_ids": [], "savings": []} | fields
    ).encode()


@parameterized.expand(
    [
        ("inside_free_tier", 500, [TIERS], 0, 0.0),
        ("across_two_tiers", 5000, [TIERS], 0, 40.0),
        ("into_the_last_tier", 20000, [TIERS], 0, 140.0),
        ("with_discount", 20000, [TIERS], 20, 112.0),
        (
            "with_addon_tiers",
            20000,
            [
                TIERS,
                [
                    {"unit_amount_usd": "0", "up_to": 1000},
                    {"unit_amount_usd": "0.002", "up_to": 10000},
                    {"unit_amount_usd": "0.001", "up_to": None},
                ],
            ],
            0,
            168.0,
        ),
    ]
)
def test_price_usage_matches_frontend_graduated_pricing(
    _name: str, usage: int, tiers: list, discount: float, expected: float
) -> None:
    assert price_usage(usage, [_tiers(entry) for entry in tiers], discount) == pytest.approx(expected)


def test_savings_are_priced_at_the_margin_and_combined_per_product() -> None:
    claims = parse_program_result(
        _result(savings=[_saving("a", low=14000, high=14000), _saving("b", low=14000, high=14000)])
    ).savings

    priced = price_savings(_billing(), claims)

    # 6,000 recordings off 20,000 all fall in the 0.005 tier, not the 0.007 average.
    assert [entry.saving_monthly for entry in priced.claims] == [
        WizardSpendRange(low=30, high=30),
        WizardSpendRange(low=30, high=30),
    ]
    # Together they remove 12,000, which reaches into the 0.01 tier.
    assert priced.saving_monthly == WizardSpendRange(low=70, high=70)
    assert priced.baseline_monthly == 140.0


@parameterized.expand(
    [
        ("unknown_field", _result(extra=True)),
        ("unsupported_version", _result(version=2)),
        ("volume_goes_up", _result(savings=[_saving(before=100, low=50, high=150)])),
        ("boolean_volume", _result(savings=[_saving() | {"before": True}])),
        ("volume_too_large_for_a_float", _result(savings=[_saving() | {"before": 10**400}])),
        ("infinite_volume", _result(savings=[_saving() | {"before": float("inf")}])),
        ("nul_in_text", _result(savings=[_saving() | {"title": "abc\x00123"}])),
        ("lone_surrogate_in_text", _result(savings=[_saving() | {"title": "abc\ud800"}])),
        ("notebook_id_is_a_path", _result(notebook_short_id="../../2/dashboards/")),
        ("billing_type_too_long", _result(savings=[_saving() | {"billing_type": "x" * 101}])),
        ("nested_past_the_stack", b"[" * 100_000 + b"]" * 100_000),
        ("duplicate_saving_ids", _result(savings=[_saving("a"), _saving("a")])),
        ("unknown_effort", _result(savings=[_saving() | {"effort": "magic"}])),
        ("effort_is_a_list", _result(savings=[_saving() | {"effort": ["code"]}])),
        ("fixed_in_is_an_object", _result(savings=[_saving() | {"fixed_in": {"pr": True}}])),
        ("not_json", b"{nope"),
    ]
)
def test_parse_program_result_rejects_invalid_files(_name: str, raw: bytes) -> None:
    with pytest.raises(InvalidProgramResultError):
        parse_program_result(raw)


def test_parse_program_result_accepts_what_the_wizard_can_publish() -> None:
    savings = [_saving(f"saving-{index}") | {"evidence": "e" * 5000, "title": "t" * 200} for index in range(30)]

    result = parse_program_result(_result(savings=savings, insight_ids=list(range(1, 80))))

    assert len(result.savings) == 30
    assert len(result.insight_ids) == 79


@pytest.mark.parametrize(
    "saving,billing",
    [
        pytest.param(_saving() | {"fixed_in": "pr"}, _billing(), id="pr_saving_without_pull_request"),
        pytest.param(_saving(), _billing(type="product_analytics"), id="saving_on_unbilled_product"),
    ],
)
def test_build_spend_projection_refuses_savings_it_cannot_stand_behind(saving: dict, billing: dict) -> None:
    result = parse_program_result(_result(savings=[saving]))

    with (
        patch(
            "products.wizard.backend.logic.artifacts.spend_projection._get_organization_billing", return_value=billing
        ),
        pytest.raises(UnpriceableSpendError),
    ):
        build_spend_projection(1, result, has_pull_request=False)
