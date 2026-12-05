"""
Per-team organization entry that the Go ai-gateway reads for the organization's AI wallet.

Shape:
    Key: cache/teams/<team_id>/team_metadata/llm_gateway_org.json
    Body:
        {
            "version": 1,
            "team_id": 123,
            "settings_computed_at": "2026-11-23T10:00:00+00:00" | null,
            "organization_id": "0190...",
            "billing_period": {"start": "2026-10-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"} | null,
            "ai_low_balance_threshold_micros": 5000000 | null,
            "ai_automatic_reload_enabled": true | false,
            "customer_trust_scores": {"ai_credits": 10},
            "ai_start_day": "2026-12-01" | null,
            "ai_end_day": "2027-01-01" | null,
            "ai_seed_micros": {"posthog_ai": 125000000, "inbox_usage": 0, "replay_vision": 0} | null,
            "subscription_past_due_since": "2026-11-03T00:00:00Z" | null,
            "has_active_subscription": true | false
        }

PostHog writes an organization's entries only while the `ai-gateway-org-wallet` flag is on for it. The gateway
charges the calls of a team with an entry to its organization's wallet. On the team's first call, it also moves the
team's balance to that wallet. So the flag decides which organizations move to the org wallet. Turning the flag off
stops the writes, and each entry stays until its TTL ends. The hourly refresh drops a team's expiry marker when its
organization has the flag off, so it stops picking the team. When PostHog can't load its flag definitions, a write
changes nothing and fails. Each entry and its marker stay as they were until a read has an answer. After the first
move, the gateway's ledger records the organization for the team, so the team stays on the org wallet without an
entry.

`version` is the entry's schema. The entry isn't signed. Every team of an organization carries the same
organization values. Admission reads the billed team's entry, so one read gives the gateway the organization
and its settings. The values come from billing's status, which `BillingManager.update_org_details` keeps on the
organization. PostHog skips a status that billing computed before the status that PostHog applied. The threshold
comes from billing's dollars, in whole micro-dollars. A change of a value rewrites every team of the
organization. A new team gets its entry when PostHog creates it, and the hourly refresh rewrites entries before
they expire. A project moved to another organization gets its new organization's entry when PostHog saves the
move.

`settings_computed_at` is the `computed_at` of the last status that changed the organization before PostHog
wrote the entry, as an ISO 8601 UTC string. It is null until PostHog applies a status with a `computed_at`, and
after a status without one changes the usage. The counters of each usage report change the organization, so a
new stamp alone doesn't rewrite the entries. The teams of one organization can carry different stamps with the
same values. Each stamp names a status whose values the entry holds.

The gateway decides the AI usage of the calls it admits from 00:00 UTC on `ai_start_day` up to 00:00 UTC on
`ai_end_day`. `ai_seed_micros` is each AI billing product's usage from billing's old counters that the gateway's
shadow amounts miss, in micro-dollars. The gateway counts it with its shadow amounts toward its spend limits and
free allocation. It is null outside the billing period that holds the organization's first shadow day. Each debit
records the entry's `settings_computed_at`. At the threshold the gateway posts a signed
reload request to PostHog's reload route, and PostHog passes it to billing. Billing's signed
`ai_reload_outcome` comes back on its queue, and PostHog relays it to the gateway.

`subscription_past_due_since` is when billing first saw the organization's subscription past due or unpaid in
Stripe, as an ISO 8601 UTC time. It is null while the subscription is current. The gateway decides what a past-due
subscription means for the calls it admits.

`has_active_subscription` is true while the organization has an active subscription or free trial, and false
otherwise. Billing invoices the wallet's overage and posts its credit on the subscription's invoice, so the gateway
pays a call from the wallet only while it is true.
"""

import os
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import OperationalError

import structlog
import posthoganalytics

from posthog.caching.ai_gateway_redis_cache import AI_GATEWAY_DEDICATED_CACHE_ALIAS
from posthog.cloud_utils import is_cloud
from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.ph_client import feature_enabled_or_false
from posthog.storage.cache_expiry_manager import (
    CacheRefreshCounts,
    refresh_expiring_caches as refresh_generic,
)
from posthog.storage.hypercache import HyperCache, HyperCacheDependencyUnavailable, HyperCacheStoreMissing, KeyType
from posthog.storage.hypercache_manager import (
    HyperCacheManagementConfig,
    get_cache_stats as _generic_cache_stats,
)

logger = structlog.get_logger(__name__)

LLM_GATEWAY_ORG_VERSION = 1
LLM_GATEWAY_ORG_CACHE_TTL = int(os.environ.get("LLM_GATEWAY_ORG_CACHE_TTL", str(60 * 60 * 24 * 7)))
LLM_GATEWAY_ORG_CACHE_MISS_TTL = int(os.environ.get("LLM_GATEWAY_ORG_CACHE_MISS_TTL", str(60 * 60)))
LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET = "llm_gateway_org_cache_expiry"

LLM_GATEWAY_ORG_FIELDS = ("id", "usage", "customer_trust_scores", "has_active_subscription")
LLM_GATEWAY_ORG_WALLET_FLAG = "ai-gateway-org-wallet"
MICROS_PER_USD = 1_000_000


def llm_gateway_org_values(organization: Organization) -> dict[str, Any]:
    """The organization's values in the entry, the same for each of its teams.

    `BillingManager.update_org_details` rewrites every team's entry when these values change. The status stamp
    stays out of them because each usage report moves it.
    """
    usage = organization.usage or {}
    period = usage.get("period")
    return {
        "organization_id": str(organization.id),
        "billing_period": {"start": period[0], "end": period[1]} if period and len(period) == 2 else None,
        "ai_low_balance_threshold_micros": _micros(usage.get("ai_low_balance_threshold_usd")),
        "ai_automatic_reload_enabled": usage.get("ai_automatic_reload_enabled") is True,
        "customer_trust_scores": organization.customer_trust_scores or {},
        "ai_start_day": usage.get("ai_start_day"),
        "ai_end_day": usage.get("ai_end_day"),
        "ai_seed_micros": usage.get("ai_seed_micros"),
        "subscription_past_due_since": usage.get("subscription_past_due_since"),
        "has_active_subscription": organization.has_active_subscription is True,
    }


def _micros(usd: str | None) -> int | None:
    return None if usd is None else int(Decimal(usd) * MICROS_PER_USD)


def _entry(team_id: int, organization: Organization) -> dict[str, Any]:
    return {
        "version": LLM_GATEWAY_ORG_VERSION,
        "team_id": team_id,
        "settings_computed_at": (organization.usage or {}).get("billing_status_computed_at"),
        **llm_gateway_org_values(organization),
    }


def _organizations(organization_ids: set[Any]) -> dict[Any, Organization]:
    return {org.id: org for org in Organization.objects.filter(id__in=organization_ids).only(*LLM_GATEWAY_ORG_FIELDS)}


class LLMGatewayOrgFlagUnknown(Exception):
    """PostHog couldn't load its flag definitions, so it can't tell whether an organization has the flag."""


def llm_gateway_org_flag(organization_id: Any) -> bool | None:
    """Whether the organization has the flag, or None when PostHog can't tell.

    Local evaluation only, so a backfill makes no network call for each team. It answers None for a flag that the
    loaded definitions don't hold. It also answers None for definitions that didn't load, because the SDK empties
    them when a load fails. PostHog's own project always holds flags, so empty definitions mean a failed load. A flag
    missing from loaded definitions is off, as it is on self-hosted, which has no flag service.
    """
    organization = str(organization_id)
    answer = posthoganalytics.feature_enabled(
        LLM_GATEWAY_ORG_WALLET_FLAG,
        organization,
        groups={"organization": organization},
        group_properties={"organization": {"id": organization}},
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )
    if answer is not None:
        return answer is True
    if not is_cloud() or _flag_definitions_loaded():
        return feature_enabled_or_false(LLM_GATEWAY_ORG_WALLET_FLAG, organization, only_evaluate_locally=True)
    return None


def _flag_definitions_loaded() -> bool:
    client = posthoganalytics.default_client
    return bool(client is not None and client.feature_flags)


def publishes_llm_gateway_org(organization_id: Any) -> bool:
    return llm_gateway_org_flag(organization_id) is True


def _team_organization_id(team: Team | int) -> Any:
    if isinstance(team, Team):
        return team.organization_id
    return Team.objects.filter(id=team).values_list("organization_id", flat=True).first()


def _batch_load_llm_gateway_org(teams: list[Team]) -> dict[int, dict[str, Any]]:
    organizations = _organizations(
        {
            organization_id
            for organization_id in {team.organization_id for team in teams}
            if publishes_llm_gateway_org(organization_id)
        }
    )
    return {
        team.id: _entry(team.id, organizations[team.organization_id])
        for team in teams
        if team.organization_id in organizations
    }


class LLMGatewayOrgDatabaseUnavailable(HyperCacheDependencyUnavailable):
    pass


def _load_llm_gateway_org(team_key: KeyType) -> dict[str, Any] | HyperCacheStoreMissing:
    # A missing team or organization is a cached miss. A database error keeps the stored entry and fails the write,
    # so the caller tries again. A cached miss there would replace a good entry and drop the team's expiry marker.
    # Any other error is a bug that a cached miss would hide from every gateway call for the team.
    try:
        team = HyperCache.team_from_key(team_key)
        organization = Organization.objects.only(*LLM_GATEWAY_ORG_FIELDS).get(id=team.organization_id)
        return _entry(team.id, organization)
    except (Team.DoesNotExist, Organization.DoesNotExist):
        return HyperCacheStoreMissing()
    except OperationalError as e:
        logger.exception("Database error loading the llm-gateway organization entry", error_type=type(e).__name__)
        raise LLMGatewayOrgDatabaseUnavailable(str(team_key)) from e


team_llm_gateway_org_hypercache = HyperCache(
    namespace="team_metadata",
    value="llm_gateway_org.json",
    token_based=False,
    load_fn=_load_llm_gateway_org,
    batch_load_fn=_batch_load_llm_gateway_org,
    cache_ttl=LLM_GATEWAY_ORG_CACHE_TTL,
    cache_miss_ttl=LLM_GATEWAY_ORG_CACHE_MISS_TTL,
    cache_alias=(AI_GATEWAY_DEDICATED_CACHE_ALIAS if AI_GATEWAY_DEDICATED_CACHE_ALIAS in settings.CACHES else None),
    expiry_sorted_set_key=LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET,
    s3_enabled=False,
)


def get_team_llm_gateway_org(team: Team | int) -> dict[str, Any] | None:
    return team_llm_gateway_org_hypercache.get_from_cache(team)


def update_team_llm_gateway_org_cache(team: Team | int, ttl: int | None = None) -> bool:
    """Writes nothing for an organization without the flag. That isn't a failure, so the refresh doesn't count it
    as one. The team's expiry marker goes, so the hourly refresh stops picking the team, and its entry stays until
    its TTL ends. When PostHog can't tell whether the organization has the flag, it changes nothing and reports a
    failure, so the refresh tries the team again."""
    flag = llm_gateway_org_flag(_team_organization_id(team))
    if flag is None:
        logger.warning("llm_gateway_org_flag_unknown", team_id=getattr(team, "id", team))
        return False
    if not flag:
        # A marker that stays due would come back in every refresh, and enough of them fill the refresh's limit.
        team_llm_gateway_org_hypercache._remove_expiry_tracking(team)
        return True
    success = team_llm_gateway_org_hypercache.update_cache(team, ttl=ttl)
    if not success:
        logger.warning("Failed to update the llm-gateway organization entry", team_id=getattr(team, "id", team))
    return success


def update_organization_llm_gateway_org_cache(organization_id: Any) -> int:
    """Rewrite the entry of every team of the organization, child environments included. Returns how many.

    Raises `LLMGatewayOrgFlagUnknown` when PostHog can't tell whether the organization has the flag, so the
    entries stay as they were and the task retries."""
    flag = llm_gateway_org_flag(organization_id)
    if flag is None:
        raise LLMGatewayOrgFlagUnknown(str(organization_id))
    if not flag:
        return 0
    organization = Organization.objects.only(*LLM_GATEWAY_ORG_FIELDS).filter(id=organization_id).first()
    if organization is None:
        return 0
    written = 0
    for team in Team.objects.filter(organization_id=organization.id).only("id", "organization_id"):
        team_llm_gateway_org_hypercache.set_cache_value(team, _entry(team.id, organization))
        written += 1
    return written


def clear_team_llm_gateway_org_cache(team: Team | int, kinds: list[str] | None = None) -> None:
    team_llm_gateway_org_hypercache.clear_cache(team, kinds=kinds)


LLM_GATEWAY_ORG_HYPERCACHE_MANAGEMENT_CONFIG = HyperCacheManagementConfig(
    hypercache=team_llm_gateway_org_hypercache,
    update_fn=update_team_llm_gateway_org_cache,
    cache_name="llm_gateway_org",
    # The batch loader reads the organization itself, so the team only needs its ids. The project id keeps
    # the refresh's select_related join valid.
    refresh_only_fields=["id", "organization_id", "project_id"],
)


def refresh_expiring_caches(ttl_threshold_hours: int = 24, limit: int = 5000) -> CacheRefreshCounts:
    return refresh_generic(LLM_GATEWAY_ORG_HYPERCACHE_MANAGEMENT_CONFIG, ttl_threshold_hours, limit)


def get_cache_stats() -> dict[str, Any]:
    return _generic_cache_stats(LLM_GATEWAY_ORG_HYPERCACHE_MANAGEMENT_CONFIG)
