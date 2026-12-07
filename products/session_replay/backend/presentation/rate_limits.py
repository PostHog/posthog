"""Rate limits on the recordings endpoints, tiered by the organization's plan."""

from __future__ import annotations

import time

from django.conf import settings
from django.core.cache import cache

import structlog
from prometheus_client import Counter
from rest_framework.throttling import SimpleRateThrottle

from posthog.auth import (
    JwtAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
)
from posthog.exceptions_capture import capture_exception
from posthog.models import Organization
from posthog.models.utils import hash_key_value
from posthog.otel_metrics import OtelInstrumentFactory
from posthog.rate_limit import PersonalApiKeyRateThrottle, is_rate_limit_enabled, team_is_allowed_to_bypass_throttle

from products.session_replay.backend.facade.contracts import RateLimitedRequest, RateLimitedView

OTEL_PLAYBACK = OtelInstrumentFactory("session-replay-playback")
logger = structlog.get_logger(__name__)


SESSION_RECORDING_THROTTLED = Counter(
    "session_recording_api_throttled_total",
    "Throttled responses from the session recording API",
    labelnames=["location", "auth_type"],
)


def count_session_recording_throttled(location: str, auth_type: str) -> None:
    SESSION_RECORDING_THROTTLED.labels(location=location, auth_type=auth_type).inc()
    OTEL_PLAYBACK.record_counter_twin(SESSION_RECORDING_THROTTLED, 1, {"location": location, "auth_type": auth_type})


def request_auth_type(request: RateLimitedRequest) -> str:
    authenticator = getattr(request, "successful_authenticator", None)
    if isinstance(authenticator, PersonalAPIKeyAuthentication):
        return "personal_api_key"
    if isinstance(authenticator, SharingAccessTokenAuthentication | SharingPasswordProtectedAuthentication):
        return "shared"
    if isinstance(authenticator, OAuthAccessTokenAuthentication):
        return "oauth"
    if isinstance(authenticator, JwtAuthentication):
        return "jwt"
    return "logged_in"


REPLAY_TIER_CACHE_TTL_SECONDS = 12 * 60 * 60

SNAPSHOT_DEFAULT_TIER = "free"


def snapshot_rates() -> dict[str, dict[str, str]]:
    return {
        "free": {
            "snapshots_burst": settings.SNAPSHOT_RATE_FREE_BURST,
            "snapshots_sustained": settings.SNAPSHOT_RATE_FREE_SUSTAINED,
        },
        "paid": {
            "snapshots_burst": settings.SNAPSHOT_RATE_PAID_BURST,
            "snapshots_sustained": settings.SNAPSHOT_RATE_PAID_SUSTAINED,
        },
        "enterprise": {
            "snapshots_burst": settings.SNAPSHOT_RATE_ENTERPRISE_BURST,
            "snapshots_sustained": settings.SNAPSHOT_RATE_ENTERPRISE_SUSTAINED,
        },
    }


SNAPSHOT_RATES = snapshot_rates()


def listing_rates() -> dict[str, dict[str, str]]:
    return {
        "free": {
            "listing_burst": settings.LISTING_RATE_FREE_BURST,
            "listing_sustained": settings.LISTING_RATE_FREE_SUSTAINED,
        },
        "paid": {
            "listing_burst": settings.LISTING_RATE_PAID_BURST,
            "listing_sustained": settings.LISTING_RATE_PAID_SUSTAINED,
        },
        "enterprise": {
            "listing_burst": settings.LISTING_RATE_ENTERPRISE_BURST,
            "listing_sustained": settings.LISTING_RATE_ENTERPRISE_SUSTAINED,
        },
    }


LISTING_RATES = listing_rates()


def get_cached_org_tier(team_id: int) -> str:
    # v2 cache key: classifier was widened to the full ENTERPRISE_FEATURES - SCALE_FEATURES
    # set plus ACCESS_CONTROL; keyed separately so stale pre-migration values don't serve.
    cache_key = f"replay_org_tier_v2_{team_id}"
    tier = cache.get(cache_key)
    if tier is not None:
        return tier

    organization = Organization.objects.filter(team=team_id).first()
    tier = organization.get_plan_tier() if organization is not None else SNAPSHOT_DEFAULT_TIER
    cache.set(cache_key, tier, REPLAY_TIER_CACHE_TTL_SECONDS)
    return tier


class _TierAwareReplayThrottle(PersonalApiKeyRateThrottle):
    def _get_rates(self) -> dict[str, dict[str, str]]:
        raise NotImplementedError("Subclasses must implement _get_rates")

    def _apply_tier_rates(self, tier: str) -> None:
        if self.scope is None:
            raise ValueError("_TierAwareReplayThrottle subclasses must set scope")
        base_scope = self.scope
        rates = self._get_rates()
        resolved_tier = tier if tier in rates else SNAPSHOT_DEFAULT_TIER
        self.rate = rates[resolved_tier][base_scope]
        self.num_requests, self.duration = self.parse_rate(self.rate)
        self.scope = f"{base_scope}_{resolved_tier}"

    def _is_personal_api_key_request(self, request) -> bool:
        return request_auth_type(request) == "personal_api_key"

    def allow_request(self, request, view):
        if self._is_personal_api_key_request(request):
            try:
                team_id = self.safely_get_team_id_from_view(view)
                tier = get_cached_org_tier(team_id) if team_id else SNAPSHOT_DEFAULT_TIER
                self._apply_tier_rates(tier)
            except Exception:
                logger.exception("replay_throttle_tier_lookup_failed")
                self._apply_tier_rates(SNAPSHOT_DEFAULT_TIER)
        return super().allow_request(request, view)


class SnapshotsBurstRateThrottle(_TierAwareReplayThrottle):
    scope = "snapshots_burst"
    rate = SNAPSHOT_RATES[SNAPSHOT_DEFAULT_TIER]["snapshots_burst"]

    def _get_rates(self) -> dict[str, dict[str, str]]:
        return snapshot_rates()


class SnapshotsSustainedRateThrottle(_TierAwareReplayThrottle):
    scope = "snapshots_sustained"
    rate = SNAPSHOT_RATES[SNAPSHOT_DEFAULT_TIER]["snapshots_sustained"]

    def _get_rates(self) -> dict[str, dict[str, str]]:
        return snapshot_rates()


class ListingBurstRateThrottle(_TierAwareReplayThrottle):
    scope = "listing_burst"
    rate = LISTING_RATES[SNAPSHOT_DEFAULT_TIER]["listing_burst"]

    def _get_rates(self) -> dict[str, dict[str, str]]:
        return listing_rates()


class ListingSustainedRateThrottle(_TierAwareReplayThrottle):
    scope = "listing_sustained"
    rate = LISTING_RATES[SNAPSHOT_DEFAULT_TIER]["listing_sustained"]

    def _get_rates(self) -> dict[str, dict[str, str]]:
        return listing_rates()


def get_replay_listing_throttle_error(request: RateLimitedRequest, view: RateLimitedView) -> str | None:
    """Return a client-facing error when replay listing throttles would block this request."""
    auth_type = request_auth_type(request)
    for throttle_cls in (ListingBurstRateThrottle, ListingSustainedRateThrottle):
        throttle = throttle_cls()
        if throttle.allow_request(request, view):
            continue
        wait = throttle.wait()
        scope = throttle.scope or "listing"
        count_session_recording_throttled(location=scope, auth_type=auth_type)
        if wait:
            return f"Rate limit exceeded. Expected available in {wait} seconds."
        return "Rate limit exceeded. Try again later."
    # None: both listing burst and sustained throttles allowed the request.
    return None


class SharingTokenReplayThrottle(SimpleRateThrottle):
    """Per-token cap for replay endpoints reached via a sharing-token authenticator."""

    scope = "replay_sharing_token"

    def __init__(self) -> None:
        # Read at instantiation so override_settings takes effect.
        self.rate = settings.REPLAY_SHARING_TOKEN_RATE
        super().__init__()

    def get_cache_key(self, request, view) -> str | None:
        auth = request.successful_authenticator
        token = getattr(getattr(auth, "sharing_configuration", None), "access_token", None)
        if not token:
            return None
        # Hash the bearer token before composing the key — mirrors PersonalApiKeyRateThrottle.
        return self.cache_format % {"scope": self.scope, "ident": hash_key_value(token)}

    def allow_request(self, request, view) -> bool:
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True
        team_id = PersonalApiKeyRateThrottle.safely_get_team_id_from_view(view)
        if team_id is not None and team_is_allowed_to_bypass_throttle(team_id):
            return True
        if super().allow_request(request, view):
            return True
        count_session_recording_throttled(location=self.scope, auth_type="sharing_token")
        return False


class _SnapshotUserRateThrottle(SimpleRateThrottle):
    """Per-user cap on blob fetches from a browser session or an OAuth token.

    The view checks it only for blob fetches, not through throttle_classes, so listing sources never uses quota.
    It does not reuse the shared user-bucket throttle, because that one counts every refusal in the global
    rate_limit_exceeded metrics, which log-only mode would fill with requests it never blocked.
    """

    scope: str
    rate_setting: str

    def __init__(self) -> None:
        # Read at instantiation so override_settings takes effect.
        self.rate = getattr(settings, self.rate_setting)
        super().__init__()

    def get_cache_key(self, request, view) -> str | None:
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}

    def allow_request(self, request, view) -> bool:
        try:
            return self._allow_request(request, view)
        except Exception as e:
            # The quota protects storage, not access, so a cache outage must not stop playback.
            capture_exception(e, {"location": "snapshot_user_rate_throttle", "scope": self.scope})
            return True

    def _allow_request(self, request, view) -> bool:
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True
        team_id = PersonalApiKeyRateThrottle.safely_get_team_id_from_view(view)
        if team_id is not None and team_is_allowed_to_bypass_throttle(team_id):
            return True
        if super().allow_request(request, view):
            return True
        enforced = settings.SNAPSHOT_USER_RATE_LIMIT_ENFORCED
        location = self.scope if enforced else f"{self.scope}_log_only"
        count_session_recording_throttled(location=location, auth_type=request_auth_type(request))
        # A client over the limit stays over it for every later request, so log once a minute per user, not per request.
        if cache.add(f"{self.scope}_logged:{request.user.pk}", 1, timeout=60):
            # Warning, not info: production drops INFO from this logger, and this line is how we see who goes over.
            logger.warning(
                "snapshot_user_rate_limit_exceeded",
                scope=self.scope,
                enforced=enforced,
                user_id=request.user.pk,
                team_id=team_id,
            )
        return not enforced


class SnapshotsUserBurstRateThrottle(_SnapshotUserRateThrottle):
    scope = "snapshots_user_burst"
    rate_setting = "SNAPSHOT_USER_RATE_BURST"


class SnapshotsUserSustainedRateThrottle(_SnapshotUserRateThrottle):
    scope = "snapshots_user_sustained"
    rate_setting = "SNAPSHOT_USER_RATE_SUSTAINED"
