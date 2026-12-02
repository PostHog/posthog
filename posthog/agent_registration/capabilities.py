from datetime import datetime

from django.db import models

from posthog.models.workload_trust_policy import WORKLOAD_TRUST_POLICY_DENIED_SCOPES
from posthog.schema_enums import ProductKey
from posthog.scopes.exposure import RISKY_SCOPE_WARNINGS, UNPRIVILEGED_SCOPES

PRE_CLAIM_SCOPES: tuple[str, ...] = ("project:read",)

# The consent screen doesn't warn about these scopes, but each one can set up a destination: `external_data_source`
# also covers data warehouse destinations, and the legacy plugin config endpoints create destinations and site apps.
DESTINATION_SCOPES: frozenset[str] = frozenset({"external_data_source:write", "plugin:write"})

# After the claim the agent acts as the person in the project. The claim page names no scope, so the token leaves out
# the scopes behind each thing the page says the agent can't do. The token is scoped to the project, so organization
# endpoints refuse it.
POST_CLAIM_SCOPES: tuple[str, ...] = tuple(
    sorted(UNPRIVILEGED_SCOPES - set(RISKY_SCOPE_WARNINGS) - WORKLOAD_TRUST_POLICY_DENIED_SCOPES - DESTINATION_SCOPES)
)

# Products an unclaimed project may turn on. Every other product needs a claim, because it sends data or messages
# out of PostHog (destinations, webhooks, workflows, batch exports), records people's screens (session replay), or
# runs AI features, and each of those needs an accountable owner.
PRE_CLAIM_PRODUCTS: frozenset[ProductKey] = frozenset(
    {ProductKey.PRODUCT_ANALYTICS, ProductKey.WEB_ANALYTICS, ProductKey.ERROR_TRACKING}
)

# The product enablement recipe that turns each product on. A product without one needs no project setting.
ENABLEMENT_RECIPES: dict[ProductKey, str] = {ProductKey.ERROR_TRACKING: "error_tracking"}


def requires_claim(product: ProductKey) -> bool:
    return product not in PRE_CLAIM_PRODUCTS


class ProductResult(models.TextChoices):
    ENABLED = "enabled"
    ALREADY_ENABLED = "already_enabled"
    INTENT_RECORDED = "intent_recorded"
    REQUIRES_CLAIM = "capability_requires_claim"


def capability_list() -> list[dict[str, object]]:
    return [
        {"capability": product, "granted": True}
        if product in PRE_CLAIM_PRODUCTS
        else {"capability": product, "granted": False, "reason": ProductResult.REQUIRES_CLAIM}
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
