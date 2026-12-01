from datetime import datetime

from django.db import models

from posthog.schema_enums import ProductKey

PRE_CLAIM_SCOPES: tuple[str, ...] = ("project:read", "product_enablement:write")

# What the agent keeps after a person claims the project. The claim page shows this list before the person approves.
POST_CLAIM_SCOPES: tuple[str, ...] = (
    "project:read",
    "product_enablement:write",
    "query:read",
    "event_definition:read",
    "property_definition:read",
    "insight:read",
    "insight:write",
    "dashboard:read",
    "dashboard:write",
    "feature_flag:read",
    "feature_flag:write",
    "error_tracking:read",
    "session_recording:read",
)

# Products an unclaimed project may turn on. They only change how this project records the data it receives.
# Every other product needs a claim, most importantly the ones that send data out of PostHog (destinations,
# batch exports, workflows), pull data in (the data warehouse) or bill for usage, because those need an
# accountable owner.
PRE_CLAIM_PRODUCTS: frozenset[ProductKey] = frozenset(
    {
        ProductKey.PRODUCT_ANALYTICS,
        ProductKey.WEB_ANALYTICS,
        ProductKey.SESSION_REPLAY,
        ProductKey.ERROR_TRACKING,
        ProductKey.FEATURE_FLAGS,
        ProductKey.EXPERIMENTS,
        ProductKey.SURVEYS,
        ProductKey.HEATMAPS,
    }
)

# The product enablement recipe that turns each product on. A product without one needs no project setting.
ENABLEMENT_RECIPES: dict[ProductKey, str] = {
    ProductKey.SESSION_REPLAY: "session_replay",
    ProductKey.ERROR_TRACKING: "error_tracking",
}


def requires_claim(product: ProductKey) -> bool:
    return product not in PRE_CLAIM_PRODUCTS


class ProductResult(models.TextChoices):
    ENABLED = "enabled"
    ALREADY_ENABLED = "already_enabled"
    INTENT_RECORDED = "intent_recorded"


def capability_list() -> list[dict[str, object]]:
    return [
        {"capability": product, "granted": True}
        if product in PRE_CLAIM_PRODUCTS
        else {"capability": product, "granted": False, "reason": "requires_claim"}
        for product in ProductKey
    ]


# Daily limits that quota limiting enforces while a project is unclaimed. Each key is a quota resource. Quota
# limiting skips an organization without `usage`, and limits only the resources that have an entry in it.
UNCLAIMED_DAILY_LIMITS: dict[str, int] = {
    "events": 10_000,
    "exceptions": 1_000,
    "recordings": 100,
    "survey_responses": 100,
    "llm_events": 1_000,
    "feature_flag_requests": 100_000,
}


def unclaimed_usage(period_start: datetime, period_end: datetime) -> dict[str, object]:
    """The `Organization.usage` an unclaimed organization starts with, in the shape billing writes."""
    return {
        **{
            resource: {"usage": 0, "limit": limit, "todays_usage": 0}
            for resource, limit in UNCLAIMED_DAILY_LIMITS.items()
        },
        "period": [period_start.isoformat(), period_end.isoformat()],
    }
