"""PostHog Desktop (`posthog_code`) tokens on the Go ai-gateway.

Shared by the desktop app's mint endpoint and the sandbox worker's mint, so it stays free of
Temporal imports.
"""

import json
import logging
import functools
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from django.conf import settings

import requests
import posthoganalytics
from prometheus_client import Counter

from posthog.constants import AvailableFeature
from posthog.exceptions_capture import capture_exception

from products.tasks.backend.feature_flags import entitled_family_models
from products.tasks.backend.logic.services.gateway_model_pin import (
    FREE_TIER_MODELS,
    PRODUCT_ALLOWED_MODELS,
    family_listing_unavailable,
    gateway_pin,
)

if TYPE_CHECKING:
    from posthog.models.organization import Organization
    from posthog.models.team.team import Team

logger = logging.getLogger(__name__)

POSTHOG_CODE_PRODUCT = "posthog_code"

# The gateway refuses an exhausted bucket, and a mint checks it first so a capped or deactivated
# org never gets a token.
PRODUCT_CREDIT_BUCKET: dict[str, str] = {
    "posthog_ai": "ai_credits",
    "posthog_code": "posthog_code_credits",
    "slack_app": "ai_credits",
    "workflows": "ai_credits",
}

# The refusal for an exhausted Desktop bucket; the app matches on it.
POSTHOG_CODE_CREDITS_EXHAUSTED_DETAIL = (
    "Your team has reached its PostHog Desktop usage limit for this billing period. "
    "See https://app.posthog.com/organization/billing for your usage and limits."
)
CREDIT_BUCKET_EXHAUSTED_DENIAL = "credit_bucket_exhausted:posthog_code_credits"

_MAX_CAP_USD = Decimal("10000")
_MAX_CAP_DECIMAL_PLACES = 6

_MIN_TTL_SECONDS = 60
_MAX_TTL_SECONDS = 86400

# One attempt on the web request path: the app re-checks with backoff, so a slow gateway must not
# hold the worker.
_MINT_TIMEOUT_SECONDS = 3

PosthogCodePlan = Literal["paid", "free"]

# The gateway's per-user spend limits for a token; see AI_GATEWAY_USER_LIMITS.
LimitTier = Literal["provisional", "standard", "power", "exempt"]

# Payload {"tier": <one of _OVERRIDE_TIERS>}, targeted on email, organization_id and team_id person
# properties. "standard" lifts an org that would otherwise be provisional.
DESKTOP_GATEWAY_LIMIT_OVERRIDE_FLAG = "posthog-desktop-gateway-limit-override"
_OVERRIDE_TIERS: frozenset[str] = frozenset({"standard", "power", "exempt"})

DESKTOP_GATEWAY_LIMIT_TIERS = Counter(
    "posthog_desktop_gateway_limit_tiers_total",
    "PostHog Desktop gateway mints by the limit tier sent (provisional/standard/power/exempt)",
    labelnames=["tier"],
)

DESKTOP_GATEWAY_MINTS = Counter(
    "posthog_desktop_gateway_token_mints_total",
    "PostHog Desktop gateway token mints, by outcome (ok/rate_limited/refused/unreachable/malformed)",
    labelnames=["outcome"],
)

# Which mint refused: the Desktop endpoint or a sandbox run's.
GatewayRefusalSurface = Literal["desktop", "sandbox"]


def record_gateway_token_refusal(surface: GatewayRefusalSurface, reason: str, *, ai_product: str) -> None:
    try:
        client = posthoganalytics.default_client
        if client is None:
            return
        client.metrics.count(
            "tasks.gateway_token.refused",
            1,
            attributes={"surface": surface, "ai_product": ai_product, "reason": reason},
        )
    except Exception:
        pass


def _team_credit_refusal(team_id: int, bucket: str) -> str | None:
    from posthog.models import Team  # noqa: PLC0415

    from ee.billing.quota_limiting import QuotaResource, get_fresh_team_limited_resources  # noqa: PLC0415

    row = Team.objects.filter(id=team_id).values_list("api_token", "organization__is_active").first()
    if not row:
        return None
    api_token, org_active = row
    if org_active is False:
        return "org_deactivated"
    if api_token and get_fresh_team_limited_resources(api_token)[QuotaResource(bucket)]:
        return f"{bucket}_exhausted"
    return None


def _report_invalid_caps(setting_name: str, problem: str) -> None:
    logger.warning("Ignoring invalid cap setting %s: %s", setting_name, problem)
    # The mint path calls this, so keep the request's locals out of the capture.
    with posthoganalytics.new_context():
        posthoganalytics.set_capture_exception_code_variables_context(False)
        capture_exception(ValueError(f"{setting_name} {problem}"), {"setting": setting_name})


def _valid_cap(value: object, setting_name: str) -> str | None:
    try:
        cap = Decimal(str(value))
    except (InvalidOperation, ValueError):
        logger.warning("Ignoring invalid cap for %s", setting_name)
        return None
    if not cap.is_finite():
        logger.warning("Ignoring invalid cap for %s", setting_name)
        return None
    exponent = cap.as_tuple().exponent
    if not isinstance(exponent, int):
        logger.warning("Ignoring invalid cap for %s", setting_name)
        return None
    decimal_places = max(0, -exponent)
    if cap <= 0 or cap > _MAX_CAP_USD or decimal_places > _MAX_CAP_DECIMAL_PLACES:
        logger.warning("Ignoring invalid cap for %s", setting_name)
        return None
    return f"{cap:f}"


@functools.lru_cache(maxsize=32)
def valid_caps(raw: str, setting_name: str) -> Mapping[str, str]:
    """Parsed once per value per process. A malformed map or entry is captured, because every mint
    would otherwise fall back to a default in silence."""
    if not raw:
        return MappingProxyType({})
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        _report_invalid_caps(setting_name, "is not a JSON object")
        return MappingProxyType({})
    caps: dict[str, str] = {}
    invalid: list[str] = []
    for key, value in parsed.items():
        cap = _valid_cap(value, setting_name)
        if cap is None:
            invalid.append(str(key))
        else:
            caps[str(key)] = cap
    if invalid:
        _report_invalid_caps(setting_name, f"has invalid entries for {sorted(invalid)}")
    return MappingProxyType(caps)


def _cap_override(raw: str, key: str, setting_name: str) -> str | None:
    return valid_caps(raw, setting_name).get(key)


def posthog_code_plan(team: "Team") -> PosthogCodePlan:
    """`paid` when the org is active and billing grants Desktop usage; the rule `quota_limits` reports."""
    if settings.DEBUG:
        return "paid"
    organization = team.organization
    if organization.is_active is not False and organization.is_feature_available(AvailableFeature.POSTHOG_CODE_USAGE):
        return "paid"
    return "free"


def model_listing_unavailable() -> bool:
    return family_listing_unavailable(POSTHOG_CODE_PRODUCT)


def plan_allowed_models(plan: PosthogCodePlan, distinct_id: str | None) -> list[str]:
    if plan != "paid":
        return list(FREE_TIER_MODELS)
    return [
        *PRODUCT_ALLOWED_MODELS[POSTHOG_CODE_PRODUCT],
        *entitled_family_models(POSTHOG_CODE_PRODUCT, distinct_id=distinct_id),
    ]


def posthog_code_billing_synced(organization: "Organization") -> bool:
    """True once billing has synced posthog_code_credits usage and a period: the inputs quota
    limiting needs before it can limit the org (ee/billing/quota_limiting.py). Billing writes an
    empty entry for an org it does not bill, so the entry must carry usage or a limit."""
    usage = organization.usage or {}
    entry = usage.get("posthog_code_credits")
    return bool(usage.get("period")) and isinstance(entry, dict) and ("usage" in entry or "limit" in entry)


# Billing's SUBSCRIBED_PAYING_TRUSTED (a paid invoice). Billing sets score 3 when a card subscribes, before any payment.
_PAID_TRUST_MINIMUM = 7.0


def best_customer_trust_score(organization: "Organization") -> float:
    """The org's best trust score across billed resources; a missing or malformed score counts as zero.
    Credit resources do not count: billing can score them from a default spend limit with no payment behind it."""
    from ee.billing.quota_limiting import (  # noqa: PLC0415 — keeps the quota limiting stack off the facade import path
        GRACE_PERIOD_EXEMPT_RESOURCES,
    )

    credit_resources = {resource.value for resource in GRACE_PERIOD_EXEMPT_RESOURCES}
    scores = organization.customer_trust_scores or {}
    return max(
        (float(v) for k, v in scores.items() if k not in credit_resources and isinstance(v, int | float)),
        default=0.0,
    )


def posthog_code_trusted(organization: "Organization") -> bool:
    """Whether the org's best trust score shows a paid invoice."""
    return best_customer_trust_score(organization) >= _PAID_TRUST_MINIMUM


def _override_tier(raw: object) -> LimitTier | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            logger.warning("desktop_gateway_token: limit override payload is not JSON")
            return None
    tier = raw.get("tier") if isinstance(raw, dict) else None
    if tier in _OVERRIDE_TIERS:
        return tier
    if raw is not None:
        logger.warning("desktop_gateway_token: limit override payload has no valid tier")
    return None


def desktop_limit_tier(
    *, organization: "Organization", team: "Team", distinct_id: str | None, email: str | None = None
) -> LimitTier:
    """The override flag's tier, else provisional until billing has synced and the org clears the
    trust minimum, else standard. A flag outage falls back to the default tier, never a looser one."""
    raw: object = None
    if distinct_id:
        # Always sent: the stored person email is client-writable ($set). Blank matches nothing.
        person_properties = {
            "organization_id": str(organization.id),
            "team_id": str(team.id),
            "email": email or "",
        }
        try:
            raw = posthoganalytics.get_feature_flag_payload(
                DESKTOP_GATEWAY_LIMIT_OVERRIDE_FLAG,
                distinct_id,
                person_properties=person_properties,
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        except Exception:
            logger.warning("desktop_gateway_token: limit override flag unavailable", exc_info=True)
    tier: LimitTier = _override_tier(raw) or (
        "standard"
        if posthog_code_billing_synced(organization) and posthog_code_trusted(organization)
        else "provisional"
    )
    DESKTOP_GATEWAY_LIMIT_TIERS.labels(tier=tier).inc()
    return tier


class DesktopGatewayMintError(Exception):
    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


def desktop_gateway_configured() -> bool:
    return bool(settings.DESKTOP_GATEWAY_URL and settings.DESKTOP_GATEWAY_MINT_KEY)


def desktop_gateway_base_url() -> str:
    return (settings.DESKTOP_GATEWAY_URL or "").rstrip("/").removesuffix("/v1")


@functools.lru_cache(maxsize=8)
def _valid_default_cap(raw: str, setting_name: str) -> str | None:
    cap = _valid_cap(raw, setting_name)
    if cap is None:
        _report_invalid_caps(setting_name, "is not a valid cap")
    return cap


def desktop_token_cap_usd(team_id: int) -> str:
    team_cap = _cap_override(
        settings.DESKTOP_GATEWAY_TOKEN_CAP_USD_OVERRIDES, str(team_id), "desktop token cap overrides"
    )
    if team_cap is not None:
        return team_cap
    return _valid_default_cap(settings.DESKTOP_GATEWAY_TOKEN_CAP_USD, "desktop token cap") or "200"


def desktop_token_ttl_seconds() -> int:
    return max(_MIN_TTL_SECONDS, min(int(settings.DESKTOP_GATEWAY_TOKEN_TTL_SECONDS), _MAX_TTL_SECONDS))


def mint_desktop_gateway_token(
    *, team_id: int, user: str, allowed_models: list[str], limit_tier: LimitTier = "standard"
) -> dict[str, Any]:
    """Mint one session token; returns Go's body. Raises DesktopGatewayMintError on any refusal or
    transport failure; the bearer never appears in logs or exception text."""
    body = {
        "cap_usd": desktop_token_cap_usd(team_id),
        "ttl_seconds": desktop_token_ttl_seconds(),
        "product": POSTHOG_CODE_PRODUCT,
        "obo": str(team_id),
        "user": user,
        "allowed_models": gateway_pin(allowed_models),
        "limit_tier": limit_tier,
    }
    try:
        response = requests.post(
            f"{desktop_gateway_base_url()}/v1/tokens",
            json=body,
            headers={"Authorization": f"Bearer {settings.DESKTOP_GATEWAY_MINT_KEY}"},
            timeout=_MINT_TIMEOUT_SECONDS,
        )
    except requests.RequestException as e:
        DESKTOP_GATEWAY_MINTS.labels(outcome="unreachable").inc()
        logger.warning("desktop gateway mint: transport failure (%s)", type(e).__name__)
        raise DesktopGatewayMintError("gateway unreachable") from e

    if response.status_code == 429:
        # The mint key's per-minute ceiling (see DESKTOP_GATEWAY_TOKEN_TTL_SECONDS), shared by every user.
        DESKTOP_GATEWAY_MINTS.labels(outcome="rate_limited").inc()
        logger.warning("desktop_gateway_token: mint rate limited by the gateway (status=429)")
        raise DesktopGatewayMintError("mint rate limited with HTTP 429", rate_limited=True)
    if response.status_code != 201:
        DESKTOP_GATEWAY_MINTS.labels(outcome="refused").inc()
        logger.warning("desktop gateway mint: refused (status=%s)", response.status_code)
        raise DesktopGatewayMintError(f"mint refused with HTTP {response.status_code}")
    try:
        minted = response.json()
    except ValueError as e:
        DESKTOP_GATEWAY_MINTS.labels(outcome="malformed").inc()
        raise DesktopGatewayMintError("mint response was not JSON") from e
    if not isinstance(minted, dict) or not minted.get("token") or not minted.get("expires_at"):
        DESKTOP_GATEWAY_MINTS.labels(outcome="malformed").inc()
        raise DesktopGatewayMintError("mint response missing token or expires_at")
    DESKTOP_GATEWAY_MINTS.labels(outcome="ok").inc()
    return minted
