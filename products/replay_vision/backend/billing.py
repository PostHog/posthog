"""Bills replay vision credits from the immutable `ReplayObservationUsage` receipt ledger, the same source the in-product quota meter reads.

Credits use the same unit as ai_credits: 1 credit = $0.01. Each observation costs a
model-dependent number of credits, frozen onto its receipt at success time so later
price changes never reprice history.
"""

import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

from django.db.models import Count, IntegerField, Sum
from django.db.models.functions import Coalesce

import structlog

from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage

logger = structlog.get_logger(__name__)

_PRICING = json.loads((Path(__file__).parents[1] / "shared" / "model_pricing.json").read_text())

CREDITS_PER_DOLLAR: int = _PRICING["credits_per_dollar"]  # 1 credit = $0.01, matching ai_credits

# Google's list prices, tracked from https://ai.google.dev/gemini-api/docs/pricing (standard tier, prompts <= 200k tokens).
GeminiTier = Literal["flash lite", "flash", "pro"]


@dataclass(frozen=True)
class GeminiModelPricing:
    tier: GeminiTier
    input_usd_per_1m: float  # Google list price per 1M input tokens
    output_usd_per_1m: float  # Google list price per 1M output tokens
    credits_per_observation: int  # what we charge (1 credit = $0.01)
    retired: bool = False  # unselectable, but frozen snapshots/receipts still need its price


# The per-model table lives in `shared/model_pricing.json`, which the frontend also reads for its price labels.
# Non-retired rows are the selectable lineup and must mirror `ScannerModel`.
# The flash tier has two options: the cheaper `gemini-3-flash-preview` (the default) and the stable
# `gemini-3.8-flash`. `gemini-3-flash-preview` is a preview id, so watch for Google retiring it and
# remap it like migration 0052 did if that happens. No pro option: Google's only pro model is a preview id.
#
# Prices are Google's standard rates; 3.8 Flash bills at half these rates until 2027-01-01
# (launch promo), which we keep as extra headroom rather than repricing credits.
#
# Credit prices are hand-set. The two flash prices (5 and 15) reproduce via `suggested_observation_credits`
# at TARGET_MARGIN; the budget tier is pinned below its suggestion to keep the 2-credit price users know.
GEMINI_MODELS: dict[str, GeminiModelPricing] = {
    model: GeminiModelPricing(**row) for model, row in _PRICING["models"].items()
}

# Typical observation shape, measured from production LLM analytics; the rasterized video dominates input.
AVG_INPUT_TOKENS_PER_OBSERVATION = 25_000
AVG_OUTPUT_TOKENS_PER_OBSERVATION = 200

# Sale price = provider token cost x this. The headroom pays for what token prices don't cover
# (rasterizing, video cache storage, retries) plus margin.
TARGET_MARGIN = 3.75


def suggested_observation_credits(info: GeminiModelPricing, margin: float = TARGET_MARGIN) -> int:
    """Suggested credits per observation for a model, derived from its token prices and a target margin."""
    input_cost_usd = AVG_INPUT_TOKENS_PER_OBSERVATION * info.input_usd_per_1m / 1_000_000
    output_cost_usd = AVG_OUTPUT_TOKENS_PER_OBSERVATION * info.output_usd_per_1m / 1_000_000
    return max(1, math.ceil((input_cost_usd + output_cost_usd) * margin * CREDITS_PER_DOLLAR))


# Keyed on the raw model-id string (not the enum) because frozen `scanner_snapshot`s and
# receipts outlive enum members; retired ids keep pricing in-flight observations.
OBSERVATION_CREDITS_BY_MODEL: dict[str, int] = {
    model: info.credits_per_observation for model, info in GEMINI_MODELS.items()
}

# Unknown models bill at the highest known price: never underbill on a mapping gap.
_FALLBACK_CREDITS = max(OBSERVATION_CREDITS_BY_MODEL.values())


# Scanner estimates are a rate per this many days, whatever the billing period's length.
ESTIMATE_MONTH_DAYS = 30


def projected_monthly_credits(model: str, estimated_observations: int | None, credit_limit: int | None) -> int | None:
    """A scanner's 30-day credit rate, capped at its own limit; None while no estimate exists."""
    if estimated_observations is None:
        return None
    credits = observation_credits_for_model(model) * estimated_observations
    return credits if credit_limit is None else min(credits, credit_limit)


def observation_credits_for_model(model: str) -> int:
    credits = OBSERVATION_CREDITS_BY_MODEL.get(model)
    if credits is None:
        logger.warning("replay_vision.unknown_model_credits", model=model, fallback=_FALLBACK_CREDITS)
        return _FALLBACK_CREDITS
    return credits


def get_replay_vision_credits_by_team(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    # Bucket by receipt write time so a late receipt is never dropped from an already-run daily report.
    rows = (
        ReplayObservationUsage.objects.filter(created_at__gte=begin, created_at__lt=end, team_id__isnull=False)
        .values("team_id")
        .annotate(total_credits=Coalesce(Sum("credits"), 0, output_field=IntegerField()))
        .values_list("team_id", "total_credits")
    )
    return cast(list[tuple[int, int]], list(rows))


def get_replay_vision_observations_by_team(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    # Count the same receipts that credits sum over (one receipt per billed observation), bucketed by
    # write time and filtered identically, so the count stays consistent with the reported credit total.
    rows = (
        ReplayObservationUsage.objects.filter(created_at__gte=begin, created_at__lt=end, team_id__isnull=False)
        .values("team_id")
        .annotate(total_observations=Count("id"))
        .values_list("team_id", "total_observations")
    )
    return cast(list[tuple[int, int]], list(rows))
