"""Short-lived AI gateway tokens for PostHog staff.

The gateway pins the staff user's distinct_id on each token, so no request header can
change who a call is attributed to.
"""

from __future__ import annotations

import hmac
import json
import base64
import hashlib
import secrets
import dataclasses
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

import requests
import structlog
from urllib3.exceptions import NewConnectionError

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.llm import gateway_internal_client
from posthog.models.activity_logging.activity_log import ActivityContextBase, ActivityLog, Change, Detail, log_activity
from posthog.models.organization import OrganizationMembership
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.user import User
from posthog.ph_client import feature_enabled_or_false
from posthog.proxy_tunnel_errors import never_reached_destination
from posthog.redis import get_client
from posthog.storage.team_llm_gateway_policy_cache import update_team_llm_gateway_policy_cache

from .facade.contracts import (
    ChangeLogEntry,
    ChangeLogPage,
    ChangeLogQuery,
    ChangeLogTool,
    ChangeLogUnavailable,
    DevTeamUsage,
    DevToken,
    DevTokenActivity,
    DevTokenRefused,
    DevTokenRequest,
    DevTokenUsage,
    DevUserUsage,
    MintedDevToken,
    OrganizationAccess,
    OrganizationLedgerEntry,
    OrganizationLedgerPage,
    OrganizationProductSpend,
    OrganizationWallet,
    OrganizationWalletUnavailable,
    ProductPricingRule,
    ProductUsage,
    ProductUsageUnavailable,
    TeamAccessChange,
    TeamCreditAdded,
    TeamCreditRefused,
    TeamCreditTopUp,
    TeamWallet,
    TeamWalletEntry,
    TeamWalletUnavailable,
)
from .facade.enums import DevTokenClient, DevTokenStatus, TeamAccessAction
from .models import DevGatewayToken

logger = structlog.get_logger(__name__)

DEV_PRODUCT = "dev"
STAFF_EMAIL_DOMAIN = "@posthog.com"
GATEWAY_TIMEOUT_SECONDS = 5
TOKEN_CAP_MIN_USD = Decimal("5")
TOKEN_TTL_MIN_SECONDS = 60 * 60
CLI_CODE_TTL_SECONDS = 120
# Versioned with the grant's shape, so a worker that cannot enforce an approved cap and TTL finds no
# grant instead of minting its defaults.
_CLI_CODE_CACHE_PREFIX = "ai_gateway_dev_cli_code:v2:"


def configured() -> bool:
    return bool(settings.DEV_GATEWAY_URL and settings.DEV_GATEWAY_MINT_KEY and settings.DEV_GATEWAY_TEAM_ID)


def gateway_base_url() -> str:
    return (settings.DEV_GATEWAY_URL or "").rstrip("/").removesuffix("/v1")


def token_max_cap_usd() -> Decimal:
    return Decimal(settings.DEV_GATEWAY_TOKEN_MAX_CAP_USD)


def token_max_ttl_seconds() -> int:
    return int(settings.DEV_GATEWAY_TOKEN_MAX_TTL_SECONDS)


# Defaults never exceed the maxima, so lowering a maximum also bounds requests that pick nothing.
def token_cap_usd() -> Decimal:
    return min(Decimal(settings.DEV_GATEWAY_TOKEN_CAP_USD), token_max_cap_usd())


def token_ttl_seconds() -> int:
    return min(int(settings.DEV_GATEWAY_TOKEN_TTL_SECONDS), token_max_ttl_seconds())


def _validate_request(request: DevTokenRequest) -> None:
    max_cap = token_max_cap_usd()
    if request.cap_usd is not None and not (TOKEN_CAP_MIN_USD <= request.cap_usd <= max_cap):
        raise DevTokenRefused(
            "invalid_request",
            f"cap_usd must be between {TOKEN_CAP_MIN_USD:.2f} and {max_cap:.2f}, got {request.cap_usd}",
            400,
        )
    max_ttl = token_max_ttl_seconds()
    if request.ttl_seconds is not None and not (TOKEN_TTL_MIN_SECONDS <= request.ttl_seconds <= max_ttl):
        raise DevTokenRefused(
            "invalid_request",
            f"ttl_seconds must be between {TOKEN_TTL_MIN_SECONDS} and {max_ttl}, got {request.ttl_seconds}",
            400,
        )


def daily_cap_usd() -> Decimal:
    return Decimal(settings.DEV_GATEWAY_DAILY_CAP_USD)


def eligibility_refusal(user: User) -> DevTokenRefused | None:
    """Impersonation is request state, so the caller checks it before this."""
    if not user.is_active or not user.is_staff:
        return DevTokenRefused("not_staff", "Developer mode is only available to PostHog staff.", 403)
    # None is a legacy account that predates verification.
    if not (user.email or "").lower().endswith(STAFF_EMAIL_DOMAIN) or user.is_email_verified is False:
        return DevTokenRefused("not_staff", "Developer mode needs a verified @posthog.com email.", 403)
    if not user.distinct_id:
        return DevTokenRefused(
            "not_staff", "Your account has no distinct_id, so spend can't be attributed to you.", 403
        )
    if not configured():
        return DevTokenRefused("unconfigured", "Developer mode is not configured on this instance.", 503)
    return None


def _counted_q(now: datetime) -> Q:
    # A token outliving the 24h window counts until it expires, even once revoked, so a revoke returns only
    # what the token did not spend.
    return Q(created_at__gte=now - timedelta(days=1)) | Q(expires_at__gt=now)


def _counted_tokens(user_id: int) -> QuerySet[DevGatewayToken]:
    return DevGatewayToken.objects.filter(_counted_q(timezone.now()), user_id=user_id)


def _frees_at(row: DevGatewayToken) -> datetime:
    day_after_mint = row.created_at + timedelta(days=1)
    if row.expires_at is not None and row.expires_at > day_after_mint:
        return row.expires_at
    return day_after_mint


def _counted_usd(row: DevGatewayToken) -> Decimal:
    return row.cap_usd if row.spent_usd is None else row.spent_usd


def _cents_up(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def _used_usd(user_id: int) -> Decimal:
    used = _counted_tokens(user_id).aggregate(total=Sum(Coalesce("spent_usd", "cap_usd")))["total"]
    return used or Decimal("0")


def _to_dto(row: DevGatewayToken, remaining: dict[str, Decimal] | None = None) -> DevToken:
    return DevToken(
        id=row.id,
        client=DevTokenClient(row.client),
        cap_usd=row.cap_usd,
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        spent_usd=row.spent_usd,
        status=(
            DevTokenStatus.REVOKED
            if row.revoked_at
            else DevTokenStatus.EXPIRED
            if row.expires_at and row.expires_at <= timezone.now()
            else DevTokenStatus.LIVE
        ),
        remaining_usd=(remaining or {}).get(row.token_hash or ""),
    )


def _available_at(user_id: int, left: Decimal) -> datetime:
    for row in sorted(_counted_tokens(user_id), key=_frees_at):
        left += _counted_usd(row)
        if left >= TOKEN_CAP_MIN_USD:
            return _frees_at(row)
    return timezone.now()


def _daily_limit_refusal(user_id: int, used: Decimal, left: Decimal) -> DevTokenRefused:
    available_at = _available_at(user_id, left)
    has_live_token = (
        _counted_tokens(user_id)
        .filter(token_hash__isnull=False, revoked_at__isnull=True, expires_at__gt=timezone.now())
        .exists()
    )
    next_step = (
        "Revoke a live token to get back what it hasn't spent, or create" if has_live_token else "You can create"
    )
    return DevTokenRefused(
        "daily_limit",
        f"You've used ${_cents_up(used):.2f} of your ${daily_cap_usd():.2f} limit, which counts tokens from the "
        f"last 24 hours and older tokens that have not expired, and a new token needs ${TOKEN_CAP_MIN_USD:.2f} left. "
        f"{next_step} another token at {available_at:%Y-%m-%d %H:%M} UTC.",
        429,
    )


def _reserve(user: User, client: DevTokenClient, requested_cap: Decimal | None) -> DevGatewayToken:
    with transaction.atomic():
        # Serializes one user's mints so two concurrent requests cannot both fit under the cap.
        User.objects.select_for_update().filter(pk=user.pk).first()
        used = _used_usd(user.pk)
        left = daily_cap_usd() - used
        if left < TOKEN_CAP_MIN_USD:
            raise _daily_limit_refusal(user.pk, used, left)
        left_cents = left.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if requested_cap is None:
            # An older client that picks nothing gets the default, trimmed to what is left.
            cap = min(token_cap_usd(), left_cents)
        elif requested_cap > left_cents:
            raise DevTokenRefused(
                "daily_limit",
                f"cap_usd is {requested_cap:.2f}, but ${left_cents:.2f} of your ${daily_cap_usd():.2f} limit is left.",
                429,
            )
        else:
            cap = requested_cap.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        return DevGatewayToken.objects.create(
            team_id=settings.DEV_GATEWAY_TEAM_ID, user=user, client=client.value, cap_usd=cap
        )


def _gateway_post(path: str, body: dict) -> requests.Response:
    return requests.post(
        f"{gateway_base_url()}{path}",
        json=body,
        headers={"Authorization": f"Bearer {settings.DEV_GATEWAY_MINT_KEY}"},
        timeout=GATEWAY_TIMEOUT_SECONDS,
        allow_redirects=False,
    )


class _UnreadableMint(DevTokenRefused):
    """The gateway answered 201, so it may have minted a token PostHog can't read."""


def _call_mint(user: User, cap: Decimal, ttl_seconds: int) -> dict:
    body = {
        "cap_usd": str(cap),
        "ttl_seconds": ttl_seconds,
        "product": DEV_PRODUCT,
        "user": user.distinct_id,
    }
    response = _gateway_post("/v1/tokens", body)
    if response.status_code != 201:
        logger.warning("ai_gateway_dev_mint_refused", status=response.status_code)
        raise DevTokenRefused(
            "mint_failed",
            f"The AI gateway rejected the request (HTTP {response.status_code}). Try again in a minute.",
            503,
        )
    try:
        minted = response.json()
    except ValueError as e:
        raise _UnreadableMint("mint_failed", "The AI gateway sent a response PostHog couldn't read.", 503) from e
    if not isinstance(minted, dict) or not minted.get("token") or not minted.get("expires_at"):
        raise _UnreadableMint("mint_failed", "The AI gateway sent a response without a token.", 503)
    return minted


def _log(actor: User | None, owner: User, row: DevGatewayToken, activity: str, changes: list[Change]) -> None:
    """A None actor is the system, such as an offboarding revoke."""
    log_activity(
        organization_id=Team.objects.only("organization_id").get(pk=row.team_id).organization_id,
        team_id=row.team_id,
        user=actor,
        was_impersonated=False,
        item_id=row.id,
        scope="DevGatewayToken",
        activity=activity,
        detail=Detail(name=f"Developer mode token for {owner.email}", changes=changes),
    )


def _never_sent(error: requests.RequestException) -> bool:
    if isinstance(error, requests.ConnectTimeout) or never_reached_destination(error):
        return True
    if not isinstance(error, (requests.Timeout, requests.ConnectionError)):
        return True
    # Refused connections and DNS failures arrive as a MaxRetryError whose reason is a NewConnectionError.
    return isinstance(getattr(error.args[0] if error.args else None, "reason", None), NewConnectionError)


def mint(user: User, client: DevTokenClient, request: DevTokenRequest | None = None) -> MintedDevToken:
    request = request or DevTokenRequest()
    _validate_request(request)
    ttl_seconds = request.ttl_seconds if request.ttl_seconds is not None else token_ttl_seconds()
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        row = _reserve(user, client, request.cap_usd)
        try:
            minted = _call_mint(user, row.cap_usd, ttl_seconds)
        except requests.RequestException as e:
            logger.warning("ai_gateway_dev_mint_unreachable", token_id=str(row.id), exc_info=True)
            # A read timeout or dropped response may follow a successful mint, so that reservation keeps counting.
            if _never_sent(e):
                row.delete()
            raise DevTokenRefused("mint_failed", "Couldn't reach the AI gateway. Try again in a minute.", 503) from e
        except _UnreadableMint:
            logger.warning("ai_gateway_dev_mint_unreadable", token_id=str(row.id))
            raise
        except Exception:
            row.delete()
            raise
        token: str = minted["token"]
        row.token_hash = hashlib.sha256(token.encode()).hexdigest()
        row.expires_at = minted["expires_at"]
        row.save(update_fields=["token_hash", "expires_at"])
        row.refresh_from_db(fields=["expires_at"])
        _log(
            user,
            user,
            row,
            "minted",
            [
                Change(type="DevGatewayToken", action="created", field="client", after=row.client),
                Change(type="DevGatewayToken", action="created", field="cap_usd", after=str(row.cap_usd)),
                Change(type="DevGatewayToken", action="created", field="expires_at", after=row.expires_at.isoformat()),
            ],
        )
        # A deactivation that lands while the gateway call is in flight finds no hash to revoke, so the
        # mint checks again now that the hash is stored.
        if ineligible_owner(user.pk) is not None:
            revoke(user, str(row.id), by_system=True)
            raise DevTokenRefused("not_staff", "Developer mode is only available to PostHog staff.", 403)
    logger.info("ai_gateway_dev_token_minted", user_id=user.pk, token_id=str(row.id), client=client.value)
    assert row.expires_at is not None
    return MintedDevToken(
        id=row.id,
        token=token,
        cap_usd=row.cap_usd,
        expires_at=row.expires_at,
        gateway_url=gateway_base_url(),
        product=DEV_PRODUCT,
    )


def _balances(tokens: list[dict]) -> dict[str, Decimal]:
    balances = {item["token_hash"]: Decimal(item["remaining_usd"]) for item in tokens}
    if not all(balance.is_finite() for balance in balances.values()):
        raise ValueError("balance is not finite")
    return balances


def _remaining_by_hash(hashes: list[str]) -> dict[str, Decimal]:
    """Best effort: the settings table still renders without remaining amounts."""
    if not hashes:
        return {}
    try:
        response = _gateway_post("/v1/tokens/status", {"token_hashes": hashes})
    except requests.RequestException:
        logger.warning("ai_gateway_dev_status_unreachable", exc_info=True)
        return {}
    if response.status_code != 200:
        logger.warning("ai_gateway_dev_status_refused", status=response.status_code)
        return {}
    try:
        return _balances(response.json()["tokens"])
    except (ValueError, KeyError, TypeError, ArithmeticError):
        logger.warning("ai_gateway_dev_status_unreadable")
        return {}


def usage(user: User) -> DevTokenUsage:
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        # Every token that counts against the limit, so each live one stays listed and revocable.
        recent = _counted_tokens(user.pk).filter(token_hash__isnull=False).order_by("-created_at")
        live_hashes = [
            row.token_hash
            for row in recent
            if row.token_hash and not row.revoked_at and row.expires_at and row.expires_at > timezone.now()
        ]
        remaining = _remaining_by_hash(live_hashes)
        tokens = [_to_dto(row, remaining) for row in recent]
        used = _used_usd(user.pk)
    return DevTokenUsage(
        daily_cap_usd=daily_cap_usd(),
        used_usd=_cents_up(used),
        token_cap_usd=token_max_cap_usd(),
        token_cap_min_usd=TOKEN_CAP_MIN_USD,
        default_cap_usd=token_cap_usd(),
        ttl_seconds=token_ttl_seconds(),
        ttl_min_seconds=TOKEN_TTL_MIN_SECONDS,
        ttl_max_seconds=token_max_ttl_seconds(),
        tokens=tokens,
    )


def token_status(token: str) -> DevToken:
    """Holding the bearer is the credential, so this reveals only what its holder can already spend."""
    if not configured():
        raise DevTokenRefused("unconfigured", "Developer mode is not configured on this instance.", 503)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        row = DevGatewayToken.objects.filter(token_hash=token_hash).first()
    if row is None:
        raise DevTokenRefused("not_found", "token is not a developer mode token", 404)
    live = not row.revoked_at and row.expires_at is not None and row.expires_at > timezone.now()
    return _to_dto(row, _remaining_by_hash([token_hash]) if live else None)


TEAM_USAGE_DAYS = 30
TEAM_ACTIVITY_LIMIT = 1000

# `$ai_product_source = 'pinned'` keeps out calls that only set an X-PostHog-Product header.
_SPEND_QUERY = """
SELECT
    properties.$ai_user AS ai_user,
    sumIf(toFloat(properties.$ai_total_cost_usd), timestamp > now() - INTERVAL 1 DAY),
    sumIf(toFloat(properties.$ai_total_cost_usd), timestamp > now() - INTERVAL 7 DAY),
    sum(toFloat(properties.$ai_total_cost_usd))
FROM events
WHERE event = '$ai_generation'
    AND timestamp > now() - INTERVAL 30 DAY
    AND properties.$ai_product = {product}
    AND properties.$ai_product_source = 'pinned'
GROUP BY ai_user
LIMIT 1000
"""


def team_usage_refusal(user: User) -> DevTokenRefused | None:
    refusal = eligibility_refusal(user)
    if refusal is not None:
        return refusal
    team = Team.objects.only("organization_id").get(pk=settings.DEV_GATEWAY_TEAM_ID)
    if not OrganizationMembership.objects.filter(user=user, organization_id=team.organization_id).exists():
        return DevTokenRefused("not_member", "Team usage is only shown to members of the paying project.", 403)
    return None


@frozen
class _Spend:
    day: Decimal = Decimal("0")
    week: Decimal = Decimal("0")
    month: Decimal = Decimal("0")


def _spend_by_distinct_id(team: Team) -> dict[str, _Spend]:
    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.AI_GATEWAY_DEV_USAGE):
        response = execute_hogql_query(
            _SPEND_QUERY,
            placeholders={"product": ast.Constant(value=DEV_PRODUCT)},
            team=team,
            query_type="ai_gateway_dev_team_spend",
        )
    return {
        str(distinct_id): _Spend(
            day=Decimal(str(day or 0)), week=Decimal(str(week or 0)), month=Decimal(str(month or 0))
        )
        for distinct_id, day, week, month in response.results or []
        if distinct_id
    }


def _activity(team_id: int, since: datetime, rows: list[DevGatewayToken]) -> list[DevTokenActivity]:
    """A revoke entry records no owner, client or cap, so those come from the token row."""
    by_id = {str(row.id): row for row in rows}
    entries = (
        ActivityLog.objects.filter(team_id=team_id, scope="DevGatewayToken", created_at__gte=since)
        .select_related("user")
        .order_by("-created_at")[:TEAM_ACTIVITY_LIMIT]
    )
    result: list[DevTokenActivity] = []
    for entry in entries:
        row = by_id.get(entry.item_id or "")
        result.append(
            DevTokenActivity(
                at=entry.created_at,
                activity=entry.activity,
                actor_email=entry.user.email if entry.user else None,
                owner_email=row.user.email if row else None,
                client=DevTokenClient(row.client) if row else None,
                cap_usd=row.cap_usd if row else None,
            )
        )
    return result


def team_usage(viewer: User) -> DevTeamUsage:
    refusal = team_usage_refusal(viewer)
    if refusal is not None:
        raise refusal
    now = timezone.now()
    day_ago = now - timedelta(days=1)
    team = Team.objects.get(pk=settings.DEV_GATEWAY_TEAM_ID)
    with team_scope(team.pk):
        since = now - timedelta(days=TEAM_USAGE_DAYS)
        rows = list(
            DevGatewayToken.objects.filter(token_hash__isnull=False, created_at__gte=since).select_related("user")
        )
    spend = _spend_by_distinct_id(team)
    users = {row.user_id: row.user for row in rows}
    known_distinct_ids = {user.distinct_id for user in users.values() if user.distinct_id}
    for user in User.objects.filter(distinct_id__in=set(spend) - known_distinct_ids):
        users[user.pk] = user
    result: list[DevUserUsage] = []
    for user in users.values():
        mine = [row for row in rows if row.user_id == user.pk]
        spent = spend.pop(user.distinct_id or "", _Spend())
        result.append(
            DevUserUsage(
                user_id=user.pk,
                email=user.email,
                distinct_id=user.distinct_id or "",
                tokens_minted_24h=sum(1 for row in mine if row.created_at >= day_ago),
                tokens_minted_30d=len(mine),
                live_tokens=sum(1 for row in mine if not row.revoked_at and row.expires_at and row.expires_at > now),
                revoked_30d=sum(1 for row in mine if row.revoked_at),
                reserved_usd_24h=sum(
                    (
                        _counted_usd(row)
                        for row in mine
                        if row.created_at >= day_ago or (row.expires_at and row.expires_at > now)
                    ),
                    Decimal("0"),
                ),
                spend_usd_24h=spent.day,
                spend_usd_7d=spent.week,
                spend_usd_30d=spent.month,
                last_minted_at=max((row.created_at for row in mine), default=None),
            )
        )
    # Spend whose $ai_user matches no PostHog user still shows, so totals reconcile.
    for distinct_id, spent in spend.items():
        result.append(
            DevUserUsage(
                user_id=None,
                email=None,
                distinct_id=distinct_id,
                tokens_minted_24h=0,
                tokens_minted_30d=0,
                live_tokens=0,
                revoked_30d=0,
                reserved_usd_24h=Decimal("0"),
                spend_usd_24h=spent.day,
                spend_usd_7d=spent.week,
                spend_usd_30d=spent.month,
                last_minted_at=None,
            )
        )
    result.sort(key=lambda u: (u.spend_usd_30d, u.tokens_minted_30d), reverse=True)
    return DevTeamUsage(paying_team_id=team.pk, users=result, activity=_activity(team.pk, since, rows))


def _revoked_balances(response: requests.Response) -> dict[str, Decimal]:
    try:
        return _balances(response.json().get("tokens", []))
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        logger.warning("ai_gateway_dev_revoke_balances_unreadable")
        return {}


def _spent_usd(row: DevGatewayToken, remaining: dict[str, Decimal]) -> Decimal | None:
    left = remaining.get(row.token_hash or "")
    if left is None:
        return None
    return max(Decimal("0"), row.cap_usd - left)


def ineligible_owner(user_id: int) -> User | None:
    """The user, read from the primary, when they no longer qualify to hold tokens."""
    user = User.objects.using("default").filter(pk=user_id).first()
    if user is None:
        return None
    refusal = eligibility_refusal(user)
    return user if refusal is not None and refusal.code == "not_staff" else None


def revoke_for_ineligible_owner(user_id: int) -> int:
    """Revokes every live token of a user who no longer qualifies, logged as a system action.
    Raises DevTokenRefused when the gateway fails, so the caller can retry."""
    if not configured():
        return 0
    user = ineligible_owner(user_id)
    return 0 if user is None else revoke(user, None, by_system=True)


def live_token_hashes(user_id: int) -> list[str]:
    # Unconfigured instances have no paying team to scope to, and every user delete calls this.
    if not configured():
        return []
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        return [
            token_hash
            for token_hash in DevGatewayToken.objects.filter(
                user_id=user_id, token_hash__isnull=False, revoked_at__isnull=True, expires_at__gt=timezone.now()
            ).values_list("token_hash", flat=True)
            if token_hash
        ]


def revoke_hashes(token_hashes: list[str]) -> None:
    """Revokes tokens whose rows are gone, such as a deleted user's. Raises DevTokenRefused so the caller can retry."""
    if not token_hashes or not configured():
        return
    try:
        response = _gateway_post("/v1/tokens/revoke", {"token_hashes": token_hashes})
    except requests.RequestException as e:
        logger.warning("ai_gateway_dev_revoke_hashes_unreachable", exc_info=True)
        raise DevTokenRefused("revoke_failed", "Couldn't reach the AI gateway.", 503) from e
    if response.status_code != 200:
        logger.warning("ai_gateway_dev_revoke_hashes_refused", status=response.status_code)
        raise DevTokenRefused(
            "revoke_failed", f"The AI gateway rejected the revoke (HTTP {response.status_code}).", 503
        )
    logger.info("ai_gateway_dev_token_hashes_revoked", count=len(token_hashes))


def sweep_ineligible_owners() -> int:
    """Backstop for revokes the user save hook missed: a lost broker message, a race, or an email moved off
    the staff domain. Returns how many owners it revoked for."""
    if not configured():
        return 0
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        owner_ids = set(
            DevGatewayToken.objects.filter(
                token_hash__isnull=False, revoked_at__isnull=True, expires_at__gt=timezone.now()
            ).values_list("user_id", flat=True)
        )
    revoked_for = 0
    for owner_id in owner_ids:
        try:
            if revoke_for_ineligible_owner(owner_id):
                revoked_for += 1
        except DevTokenRefused:
            logger.warning("ai_gateway_dev_sweep_revoke_failed", user_id=owner_id)
    return revoked_for


def revoke(user: User, token_id: str | None, *, by_system: bool = False) -> int:
    """Returns the gateway's revoked count. Rows are marked revoked only after the gateway confirms."""
    if not configured():
        raise DevTokenRefused("unconfigured", "Developer mode is not configured on this instance.", 503)
    with team_scope(settings.DEV_GATEWAY_TEAM_ID):
        rows = DevGatewayToken.objects.filter(
            user_id=user.pk, token_hash__isnull=False, revoked_at__isnull=True, expires_at__gt=timezone.now()
        )
        if token_id is not None:
            rows = rows.filter(id=token_id)
        targets = list(rows)
        if token_id is not None and not targets:
            raise DevTokenRefused("not_found", f"Token {token_id} is already revoked or expired.", 404)
        if not targets:
            return 0
        try:
            response = _gateway_post("/v1/tokens/revoke", {"token_hashes": [row.token_hash for row in targets]})
        except requests.RequestException as e:
            logger.warning("ai_gateway_dev_revoke_unreachable", user_id=user.pk, exc_info=True)
            raise DevTokenRefused("revoke_failed", "Couldn't reach the AI gateway. Try again in a minute.", 503) from e
        if response.status_code != 200:
            logger.warning("ai_gateway_dev_revoke_refused", user_id=user.pk, status=response.status_code)
            raise DevTokenRefused(
                "revoke_failed",
                f"The AI gateway rejected the revoke (HTTP {response.status_code}). Try again in a minute.",
                503,
            )
        try:
            revoked_count = int(response.json().get("revoked_count", 0))
        except (ValueError, AttributeError, TypeError):
            revoked_count = 0
        # The gateway fails the whole request if any hash fails, so a short count means some tokens
        # were already gone (expired or revoked elsewhere) and every target is dead either way.
        if revoked_count != len(targets):
            logger.warning(
                "ai_gateway_dev_revoke_count_mismatch", user_id=user.pk, sent=len(targets), revoked=revoked_count
            )
        remaining = _revoked_balances(response)
        revoked_at = timezone.now()
        updated_rows: list[DevGatewayToken] = []
        with transaction.atomic():
            for row in targets:
                row.spent_usd = _spent_usd(row, remaining)
                updated = DevGatewayToken.objects.filter(pk=row.pk, spent_usd__isnull=True).update(
                    revoked_at=revoked_at, spent_usd=row.spent_usd
                )
                if updated:
                    updated_rows.append(row)
        # The queryset update skips save(), so each revoke is logged by hand.
        for row in updated_rows:
            _log(
                None if by_system else user,
                user,
                row,
                "revoked",
                [
                    Change(type="DevGatewayToken", action="changed", field="revoked_at", after=revoked_at.isoformat()),
                    Change(
                        type="DevGatewayToken",
                        action="changed",
                        field="spent_usd",
                        after=None if row.spent_usd is None else str(row.spent_usd),
                    ),
                ],
            )
    logger.info("ai_gateway_dev_tokens_revoked", user_id=user.pk, count=len(targets), by_system=by_system)
    return revoked_count


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _code_key(code: str) -> str:
    return _CLI_CODE_CACHE_PREFIX + hashlib.sha256(code.encode()).hexdigest()


def authorize_cli(user: User, code_challenge: str, request: DevTokenRequest | None = None) -> str:
    """Issues a one-time code the browser hands to the CLI's loopback listener. Only the
    holder of the PKCE verifier behind `code_challenge` can exchange it. The token gets the
    cap and lifetime approved in the browser; the exchange cannot change them."""
    request = request or DevTokenRequest()
    _validate_request(request)
    code = secrets.token_urlsafe(32)
    grant = {
        "user_id": user.pk,
        "challenge": code_challenge,
        "cap_usd": None if request.cap_usd is None else str(request.cap_usd),
        "ttl_seconds": request.ttl_seconds,
    }
    # The plain client talks to the primary, so the exchange can't miss a grant on a lagging replica.
    get_client().set(_code_key(code), json.dumps(grant), ex=CLI_CODE_TTL_SECONDS)
    return code


def exchange_cli_code(code: str, code_verifier: str) -> MintedDevToken:
    # GET and DEL in one MULTI, so a replayed code reads nothing. GETDEL would need Redis 6.2.
    pipe = get_client().pipeline(transaction=True)
    pipe.get(_code_key(code))
    pipe.delete(_code_key(code))
    raw, _ = pipe.execute()
    grant = json.loads(raw) if raw else None
    if not isinstance(grant, dict):
        raise DevTokenRefused("invalid_code", "code is unknown, expired or already used", 400)
    if not hmac.compare_digest(_s256(code_verifier), grant["challenge"]):
        raise DevTokenRefused("invalid_code", "code_verifier does not match the code_challenge", 400)
    user = User.objects.filter(pk=grant["user_id"]).first()
    if user is None:
        raise DevTokenRefused("invalid_code", "code is unknown, expired or already used", 400)
    refusal = eligibility_refusal(user)
    if refusal is not None:
        raise refusal
    cap = grant.get("cap_usd")
    return mint(
        user,
        DevTokenClient.CLI,
        DevTokenRequest(cap_usd=None if cap is None else Decimal(cap), ttl_seconds=grant.get("ttl_seconds")),
    )


# Upper bound on a single staff top-up, to catch fat-fingered amounts.
MAX_TEAM_CREDIT_USD = Decimal("1000000")
TEAM_CREDIT_SCOPE = "AIGatewayCredit"

_ACCESS_FIELDS: dict[TeamAccessAction, tuple[str, bool]] = {
    TeamAccessAction.ENABLE: ("llm_gateway_enabled_at", True),
    TeamAccessAction.UNENABLE: ("llm_gateway_enabled_at", False),
    TeamAccessAction.REVOKE: ("llm_gateway_revoked_at", True),
    TeamAccessAction.UNREVOKE: ("llm_gateway_revoked_at", False),
}


@dataclasses.dataclass(frozen=True)
class TeamCreditActivityContext(ActivityContextBase):
    amount_usd: str
    reason: str
    balance_usd: str


def change_team_access(team_id: int, action: TeamAccessAction) -> TeamAccessChange:
    team = Team.objects.get(pk=team_id)
    field, set_now = _ACCESS_FIELDS[action]
    previous_at = getattr(team, field)
    changed = (previous_at is None) == set_now
    if changed:
        setattr(team, field, timezone.now() if set_now else None)
        team.save()
    # Sync write: the post_save signal's Celery task races the caller, and a no-op skips team.save(), so the
    # signal never fires for it.
    update_team_llm_gateway_policy_cache(team)
    return TeamAccessChange(team_id=team.id, action=action, changed=changed, previous_at=previous_at)


def add_team_credit(
    team_id: int, amount_usd: Decimal, reason: str, form_nonce: str, actor: User, was_impersonated: bool
) -> TeamCreditAdded:
    reason = reason.strip()
    if not reason:
        raise TeamCreditRefused("Reason is required")
    # is_finite() rejects NaN/sNaN/±Inf before `amount_usd <= 0`, which raises on NaN.
    if not amount_usd.is_finite() or amount_usd <= 0:
        raise TeamCreditRefused("Amount must be a positive number")
    if amount_usd > MAX_TEAM_CREDIT_USD:
        raise TeamCreditRefused(f"Amount exceeds the ${MAX_TEAM_CREDIT_USD:,} per-top-up limit")
    team = Team.objects.get(pk=team_id)
    # Bind the key to the amount and reason, so editing the amount after a submit makes a new key instead of
    # replaying the earlier top-up, while a double submit of the same form reuses it.
    idempotency_key = hashlib.sha256(f"{form_nonce}:{amount_usd}:{reason}".encode()).hexdigest()
    try:
        result = gateway_internal_client.add_credit(
            team.id, str(team.organization_id), str(amount_usd), reason, idempotency_key
        )
    except gateway_internal_client.AIGatewayInternalError as exc:
        logger.warning(
            "ai_gateway_team_credit_failed",
            team_id=team.id,
            amount_usd=str(amount_usd),
            error=str(exc),
            triggered_by=actor.email,
        )
        raise TeamCreditRefused(f"Failed to add credit: {exc}") from exc
    logger.info(
        "ai_gateway_team_credit_added",
        team_id=team.id,
        amount_usd=str(amount_usd),
        entry_id=result.entry_id,
        duplicate=result.duplicate,
        triggered_by=actor.email,
    )
    _record_team_credit(team, result.entry_id, result.amount_usd, result.balance_usd, reason, actor, was_impersonated)
    return TeamCreditAdded(
        entry_id=result.entry_id,
        amount_usd=result.amount_usd,
        balance_usd=result.balance_usd,
        duplicate=result.duplicate,
    )


def _record_team_credit(
    team: Team,
    entry_id: str,
    amount_usd: str,
    balance_usd: str,
    reason: str,
    actor: User,
    was_impersonated: bool,
) -> None:
    # The audit is keyed by the ledger entry_id, so it is written whenever one is missing: a replay backfills the
    # audit if an earlier attempt lost it after the money moved. The credit and this record cannot share a
    # transaction, and the credit already succeeded, so an audit failure is logged and swallowed. The existence
    # check dedupes best-effort.
    try:
        if ActivityLog.objects.filter(scope=TEAM_CREDIT_SCOPE, team_id=team.id, item_id=entry_id).exists():
            return
        log_activity(
            organization_id=team.organization_id,
            team_id=team.id,
            user=actor,
            was_impersonated=was_impersonated,
            item_id=entry_id,
            scope=TEAM_CREDIT_SCOPE,
            activity="credit_added",
            detail=Detail(
                name=f"AI gateway credit — ${amount_usd}",
                type="admin_add_credit",
                context=TeamCreditActivityContext(amount_usd=amount_usd, reason=reason, balance_usd=balance_usd),
            ),
        )
    except Exception:
        logger.warning(
            "ai_gateway_team_credit_audit_failed",
            team_id=team.id,
            entry_id=entry_id,
            triggered_by=actor.email,
            exc_info=True,
        )


def recent_team_credits(team_id: int, limit: int) -> list[TeamCreditTopUp]:
    entries = (
        ActivityLog.objects.filter(scope=TEAM_CREDIT_SCOPE, team_id=team_id, activity="credit_added")
        .select_related("user")
        .order_by("-created_at")[:limit]
    )
    top_ups = []
    for entry in entries:
        context = (entry.detail or {}).get("context") or {}
        top_ups.append(
            TeamCreditTopUp(
                created_at=entry.created_at,
                amount_usd=str(context.get("amount_usd", "?")),
                reason=str(context.get("reason", "")),
                actor_email=entry.user.email if entry.user else None,
            )
        )
    return top_ups


def team_wallet(team_id: int) -> TeamWallet:
    try:
        wallet = gateway_internal_client.get_wallet(team_id)
    except gateway_internal_client.AIGatewayNotConfigured as exc:
        raise TeamWalletUnavailable("The AI gateway internal API is not configured in this region.") from exc
    except gateway_internal_client.AIGatewayInternalError as exc:
        raise TeamWalletUnavailable(f"The wallet is unavailable: {exc}") from exc
    return TeamWallet(
        known=wallet.known,
        has_ledger=wallet.has_ledger,
        balance_usd=wallet.balance,
        recent=[
            TeamWalletEntry(when=entry.when, kind=entry.kind, amount=entry.amount, reference=entry.reference)
            for entry in wallet.recent
        ],
    )


# One flag for every AI gateway control plane view in the admin console, so a staff member gets them together.
CONTROL_PLANE_FLAG = "ai-gateway-control-plane"


def control_plane_enabled(user: User) -> bool:
    return feature_enabled_or_false(
        CONTROL_PLANE_FLAG,
        str(user.distinct_id),
        person_properties={"email": user.email},
        send_feature_flag_events=False,
    )


def organization_access(org_id: str) -> OrganizationAccess:
    teams = Team.objects.filter(organization_id=org_id)
    return OrganizationAccess(
        teams=teams.count(),
        enrolled=teams.filter(llm_gateway_enabled_at__isnull=False, llm_gateway_revoked_at__isnull=True).count(),
    )


def _gateway_usd(value: object, field: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise gateway_internal_client.AIGatewayInternalError(f"{field} is not a decimal, got {value!r}") from exc
    # Decimal parses "NaN" and "Infinity", which cannot be summed, sorted or shown as an amount.
    if not amount.is_finite():
        raise gateway_internal_client.AIGatewayInternalError(f"{field} is not a decimal, got {value!r}")
    return amount


def organization_wallet(org_id: str, start: date, end: date) -> OrganizationWallet:
    try:
        spend = gateway_internal_client.get_org_spend(org_id, start, end)
        return OrganizationWallet(
            balance_usd=_gateway_usd(spend.balance_usd, "balance_usd"),
            charged_usd=_gateway_usd(spend.spend_usd, "spend_usd"),
            free_usd=_gateway_usd(spend.free_usd, "free_usd"),
            products=[
                OrganizationProductSpend(
                    product=product.product,
                    charged_usd=_gateway_usd(product.spend_usd, "spend_usd"),
                    free_usd=_gateway_usd(product.free_usd, "free_usd"),
                )
                for product in spend.products
            ],
            truncated=spend.truncated,
        )
    except gateway_internal_client.AIGatewayNotConfigured as exc:
        raise OrganizationWalletUnavailable("The AI gateway internal API is not configured in this region.") from exc
    except gateway_internal_client.AIGatewayInternalError as exc:
        raise OrganizationWalletUnavailable(f"The wallet is unavailable: {exc}") from exc


def organization_ledger(org_id: str, limit: int, cursor: str | None) -> OrganizationLedgerPage:
    try:
        page = gateway_internal_client.get_org_ledger(org_id, limit, cursor)
        return OrganizationLedgerPage(
            entries=[
                OrganizationLedgerEntry(
                    when=_gateway_time(row.when, "when"),
                    kind=row.kind,
                    team_id=row.team_id,
                    amount_usd=_gateway_usd(row.amount_usd, "amount_usd"),
                    list_cost_usd=None
                    if row.list_cost_usd is None
                    else _gateway_usd(row.list_cost_usd, "list_cost_usd"),
                    charge_kind=row.charge_kind,
                    pool_type=row.pool_type,
                    reference=row.reference,
                )
                for row in page.rows
            ],
            next_cursor=page.next_cursor,
        )
    except gateway_internal_client.AIGatewayNotConfigured as exc:
        raise OrganizationWalletUnavailable("The AI gateway internal API is not configured in this region.") from exc
    except gateway_internal_client.AIGatewayInternalError as exc:
        raise OrganizationWalletUnavailable(f"Ledger entries are unavailable: {exc}") from exc


@frozen
class _ChangeLogTool:
    key: str
    label: str
    # The gateway filters by one prefix of the action name, so a tool is the actions that share one.
    action_prefix: str
    # Gateway action name to what the change log calls it.
    changes: dict[str, str]


# Every action the gateway records for a manual write. An action that is missing here shows under its gateway
# name and is found only without a tool filter.
_CHANGE_LOG_TOOLS = (
    _ChangeLogTool(
        key="routing",
        label="Routing",
        action_prefix="routing_policy.",
        changes={"routing_policy.set": "Routing policy set", "routing_policy.clear": "Routing policy cleared"},
    ),
    _ChangeLogTool(
        key="host-overrides",
        label="Host overrides",
        action_prefix="host_override.",
        changes={"host_override.set": "Host override set", "host_override.clear": "Host override cleared"},
    ),
    _ChangeLogTool(
        key="provider-rates",
        label="Provider rates and models",
        action_prefix="catalog.",
        changes={
            "catalog.model.add": "Model added",
            "catalog.model.set_price": "Model price set",
            "catalog.model.disable": "Model disabled",
            "catalog.model.enable": "Model enabled",
            "catalog.model.remove": "Model removed",
            "catalog.refresh": "Price feed refreshed",
        },
    ),
    _ChangeLogTool(
        key="products",
        label="Products",
        action_prefix="product_pricing_policy.",
        changes={
            "product_pricing_policy.set": "Pricing rule set",
            "product_pricing_policy.clear": "Pricing rule cleared",
        },
    ),
    _ChangeLogTool(
        key="rate-limits",
        label="Rate limits",
        action_prefix="team.rate_limit",
        changes={
            "team.rate_limit.set": "Rate limit set",
            "team.rate_limit.clear": "Rate limit cleared",
            "team.rate_limit.reset": "Rate limit reset",
            "team.rate_limit_embeddings.set": "Embeddings rate limit set",
            "team.rate_limit_embeddings.clear": "Embeddings rate limit cleared",
        },
    ),
    _ChangeLogTool(
        key="caps",
        label="Caps",
        action_prefix="team.cap.",
        changes={"team.cap.set": "Cap set", "team.cap.delete": "Cap deleted"},
    ),
    _ChangeLogTool(
        key="budgets",
        label="Budgets",
        action_prefix="team.budget.",
        changes={"team.budget.set": "Budget set", "team.budget.delete": "Budget deleted"},
    ),
    _ChangeLogTool(
        key="scoped-tokens",
        label="Scoped tokens",
        action_prefix="team.scoped_tokens.",
        changes={"team.scoped_tokens.revoke": "Scoped tokens revoked"},
    ),
    _ChangeLogTool(
        key="wallet-credits",
        label="Wallet credits",
        action_prefix="account.credits.",
        changes={"account.credits.topup": "Credit added", "account.credits.reversal": "Credit reversed"},
    ),
    _ChangeLogTool(
        key="balance-transfers",
        label="Balance transfers",
        action_prefix="team.balance.",
        changes={"team.balance.transfer_to_org": "Team balance moved to its organization"},
    ),
)
_CHANGE_LABELS = {action: label for tool in _CHANGE_LOG_TOOLS for action, label in tool.changes.items()}


def change_log_tools() -> list[ChangeLogTool]:
    return [ChangeLogTool(key=tool.key, label=tool.label) for tool in _CHANGE_LOG_TOOLS]


def _utc_midnight(day: date | None) -> datetime | None:
    return None if day is None else datetime.combine(day, time.min, tzinfo=UTC)


def change_log(query: ChangeLogQuery) -> ChangeLogPage:
    action_prefix = ""
    if query.tool is not None:
        prefixes = {tool.key: tool.action_prefix for tool in _CHANGE_LOG_TOOLS}
        if query.tool not in prefixes:
            raise ValueError(f"tool must be one of {', '.join(prefixes)}, got {query.tool!r}")
        action_prefix = prefixes[query.tool]
    try:
        page = gateway_internal_client.list_admin_actions(
            action_prefix=action_prefix,
            actor=query.actor,
            target=query.target,
            start=_utc_midnight(query.start),
            end=_utc_midnight(query.end),
            limit=query.limit,
            cursor=query.cursor,
        )
        return ChangeLogPage(
            entries=[
                ChangeLogEntry(
                    at=_gateway_time(row.when, "when"),
                    actor=row.actor,
                    change=_CHANGE_LABELS.get(row.action, row.action),
                    target=row.target,
                    status=row.status,
                    reason=row.reason,
                )
                for row in page.rows
            ],
            next_cursor=page.next_cursor,
        )
    except gateway_internal_client.AIGatewayNotConfigured as exc:
        raise ChangeLogUnavailable("The AI gateway internal API is not configured in this region.") from exc
    except gateway_internal_client.AIGatewayInternalError as exc:
        raise ChangeLogUnavailable(f"The change log is unavailable: {exc}") from exc


def _gateway_time(value: str, field: str) -> datetime:
    try:
        at = datetime.fromisoformat(value)
    except ValueError as exc:
        raise gateway_internal_client.AIGatewayInternalError(f"{field} is not RFC3339, got {value!r}") from exc
    if at.tzinfo is None:
        raise gateway_internal_client.AIGatewayInternalError(f"{field} is not RFC3339, got {value!r}")
    try:
        return at.astimezone(UTC)
    except OverflowError as exc:
        raise gateway_internal_client.AIGatewayInternalError(f"{field} is out of range, got {value!r}") from exc


def product_usage(start: date, end: date) -> list[ProductUsage]:
    params = {
        "group_by": "product",
        "from": f"{start.isoformat()}T00:00:00Z",
        "to": f"{end.isoformat()}T00:00:00Z",
    }
    try:
        rules = {
            policy.product: ProductPricingRule(kind=policy.kind, rate_bps=policy.rate_bps)
            for policy in gateway_internal_client.get_pricing_policies()
        }
        # A product with a rule and no usage still gets a row.
        totals: dict[str | None, tuple[Decimal, Decimal]] = {product: (Decimal(0), Decimal(0)) for product in rules}
        for row in gateway_internal_client.get_usage_report_rows(params):
            keys = row.get("keys")
            # The gateway sends a null product for usage with no product, so a missing key is a malformed row.
            product = keys.get("product", "") if isinstance(keys, dict) else ""
            if product is not None and (not isinstance(product, str) or not product):
                raise gateway_internal_client.AIGatewayInternalError("usage report row had no product key")
            price, cost = totals.get(product, (Decimal(0), Decimal(0)))
            totals[product] = (
                price + _gateway_usd(row.get("charged_usd"), "charged_usd"),
                cost + _gateway_usd(row.get("list_usd"), "list_usd"),
            )
    except gateway_internal_client.AIGatewayNotConfigured as exc:
        raise ProductUsageUnavailable("The AI gateway internal API is not configured in this region.") from exc
    except gateway_internal_client.AIGatewayInternalError as exc:
        raise ProductUsageUnavailable(f"The products report is unavailable: {exc}") from exc
    products = [
        ProductUsage(product=product, pricing_rule=rules.get(product or ""), price_usd=price, cost_usd=cost)
        for product, (price, cost) in totals.items()
    ]
    return sorted(products, key=lambda usage: (-usage.price_usd, usage.product is None, usage.product or ""))
