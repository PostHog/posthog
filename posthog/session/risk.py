from dataclasses import dataclass
from datetime import datetime
from enum import Enum, IntEnum
from math import asin, cos, radians, sin, sqrt
from typing import Any, Optional

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.sessions.backends.base import SessionBase
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

import structlog
import posthoganalytics
from loginas.utils import is_impersonated_session

from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.geoip import get_geoip_location
from posthog.models import User
from posthog.session.activity import session_public_id
from posthog.session.models import Session
from posthog.utils import get_trusted_client_ip

logger = structlog.get_logger(__name__)

# Per-process circuit breaker for the dedup cache: how many consecutive failures still emit (and log)
# before we assume a real outage and stay quiet rather than emitting once per request.
#
# The count is deliberately approximate. Separate workers are separate processes and so hold separate
# counters, which is the intent — each one throttles its own logging. Within a process, `+= 1` is a
# read-modify-write and two threads can lose an increment between them, while the `= 0` reset is a
# single store and can't tear. A lost increment can only make the breaker trip later, never sooner,
# because the count rises solely on real failures — so the worst case is a few extra events during an
# outage, which is the direction we'd rather err in anyway.
_CACHE_FAILURE_EMIT_LIMIT = 10
_consecutive_cache_failures = 0


class RiskSignal(str, Enum):
    IMPOSSIBLE_TRAVEL = "impossible_travel"
    UA_CHANGE = "ua_change"
    NEW_COUNTRY = "new_country"


class RiskTier(IntEnum):
    NONE = 0
    MEDIUM = 1
    HIGH = 2


class RiskAction(str, Enum):
    NONE = "none"
    STEP_UP = "step_up"
    SESSION_ENDED = "session_ended"


@dataclass
class Baseline:
    latitude: Optional[float]
    longitude: Optional[float]
    country_code: Optional[str]
    ua_signature: Optional[str]
    baseline_at: Optional[datetime]  # when this known-good snapshot was recorded


@frozen
class Context:
    latitude: Optional[float]
    longitude: Optional[float]
    country_code: Optional[str]
    ua_signature: Optional[str]
    ip: Optional[str] = None


def ua_signature(user_agent: Optional[str]) -> Optional[str]:
    if not user_agent:
        return None
    from user_agents import parse  # noqa: PLC0415 — heavy dep, request-time only (matches get_short_user_agent)

    ua = parse(user_agent)
    device = "mobile" if ua.is_mobile else "tablet" if ua.is_tablet else "pc" if ua.is_pc else "other"
    return f"{ua.browser.family}|{ua.os.family}|{device}".lower()


def current_request_context(request: HttpRequest) -> Context:
    """Client IP, geo and UA signature for the current request, used by evaluate_session_risk to score
    against the baseline, to advance it, and to report it."""
    # Trusted-proxy-validated IP: a spoofed X-Forwarded-For must not drive a security decision.
    ip = get_trusted_client_ip(request)
    loc = get_geoip_location(ip) if ip else {}
    return Context(
        latitude=loc.get("latitude"),
        longitude=loc.get("longitude"),
        country_code=loc.get("country_code"),
        ua_signature=ua_signature(request.headers.get("user-agent")),
        ip=ip,
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def evaluate_signals(baseline: Baseline, ctx: Context, *, now: datetime) -> set[RiskSignal]:
    signals: set[RiskSignal] = set()

    # A *missing* user agent counts as a change, not as "nothing to compare". Session-cookie auth is
    # browser traffic and browsers always send the header, so its absence is itself anomalous — and
    # treating it as neutral would let a caller drop the header to avoid tripping the device axis.
    if baseline.ua_signature and baseline.ua_signature != ctx.ua_signature:
        signals.add(RiskSignal.UA_CHANGE)

    if baseline.country_code and ctx.country_code and baseline.country_code != ctx.country_code:
        signals.add(RiskSignal.NEW_COUNTRY)

    if (
        baseline.latitude is not None
        and baseline.longitude is not None
        and baseline.baseline_at is not None
        and ctx.latitude is not None
        and ctx.longitude is not None
    ):
        distance = haversine_km(baseline.latitude, baseline.longitude, ctx.latitude, ctx.longitude)
        # Clamp elapsed to a floor rather than gating the check on it: a short gap with a huge
        # distance is the *most* impossible travel, so it must not be skipped. The floor only bounds
        # the implied velocity (and avoids div-by-zero / negative elapsed from clock skew).
        elapsed = max((now - baseline.baseline_at).total_seconds(), settings.RISK_ELAPSED_FLOOR_S)
        if (
            distance > settings.RISK_DISTANCE_FLOOR_KM
            and distance / (elapsed / 3600.0) > settings.RISK_VELOCITY_MAX_KMH
        ):
            signals.add(RiskSignal.IMPOSSIBLE_TRAVEL)

    return signals


# The independent axes a signal can observe. impossible_travel and new_country are both derived from
# a single geoip lookup on a single IP, so they corroborate each other only in appearance. Every
# RiskSignal must belong to exactly one axis or tier_for would silently cap it at MEDIUM forever.
# Stands in for an absent user agent in telemetry, so a request that sent no header groups as its own
# value in a breakdown instead of disappearing into null.
MISSING_UA = "missing"

NETWORK_SIGNALS = frozenset({RiskSignal.IMPOSSIBLE_TRAVEL, RiskSignal.NEW_COUNTRY})
DEVICE_SIGNALS = frozenset({RiskSignal.UA_CHANGE})


def tier_for(signals: set[RiskSignal], *, device_comparable: bool) -> RiskTier:
    """HIGH ends the session, so it wants corroboration across both axes: the request came from an
    unexpected network *and* an unexpected device. VPN, relay and carrier-NAT egress moves the apparent
    location on its own, so network signals alone — however many — only warrant a step-up re-auth.

    `device_comparable` is False when the baseline holds no user agent to compare against. Then the
    device axis can't clear or confirm anything, so a network anomaly escalates on its own rather than
    leaving the session permanently un-escalatable.

    Note the device axis reads a client-supplied header, so it can only ever be evidence, never proof:
    a caller that replays the recorded user agent will not trip it. See the PR for the residual risk.
    """
    if not signals:
        return RiskTier.NONE
    network = bool(signals & NETWORK_SIGNALS)
    device = bool(signals & DEVICE_SIGNALS)
    if network and (device or not device_comparable):
        return RiskTier.HIGH
    return RiskTier.MEDIUM


@dataclass(frozen=True)
class RiskFlags:
    detection: bool
    step_up: bool
    session_end: bool


# Staff sessions get every protection without a flag lookup, so a flag change or a flag that fails to load
# (which evaluates to off) cannot weaken a staff session.
STAFF_RISK_FLAGS = RiskFlags(detection=True, step_up=True, session_end=True)


def _enabled(key: str, user: User) -> bool:
    # only_evaluate_locally keeps this off the network on the request hot path; an unloaded
    # flag returns None, which bool() collapses to False (fail-closed for enforcement).
    return bool(
        posthoganalytics.feature_enabled(
            key,
            str(user.distinct_id),
            person_properties={"email": user.email},
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    )


def risk_flags(user: User) -> RiskFlags:
    # session-risk-detection is the master gate: off ⇒ everything off.
    if not _enabled("session-risk-detection", user):
        return RiskFlags(detection=False, step_up=False, session_end=False)
    return RiskFlags(
        detection=True,
        step_up=_enabled("session-risk-step-up", user),
        session_end=_enabled("session-risk-session-end", user),
    )


def _baseline_for_session(session: SessionBase, session_key: str) -> Optional[Baseline]:
    # The session store already fetched this row to read session_data, so reuse it rather than issue a
    # second SELECT for the same row on the same request — this runs on every authenticated request.
    # Falls back to a query for stores that expose no loaded row (another engine, or a new session).
    loaded = getattr(session, "loaded_row", None)
    if loaded is not None:
        return Baseline(
            latitude=loaded.latitude,
            longitude=loaded.longitude,
            country_code=loaded.country_code,
            ua_signature=loaded.ua_signature,
            baseline_at=loaded.baseline_at,
        )
    row = (
        Session.objects.filter(session_key=session_key)
        .values("latitude", "longitude", "country_code", "ua_signature", "baseline_at")
        .first()
    )
    if row is None:
        return None
    return Baseline(**row)


def advance_baseline(session_key: str, baseline: Baseline, ctx: Context, *, now: datetime) -> None:
    """Record the current request as the new known-good baseline. Called only for low-risk (NONE)
    requests, so a suspicious request can never become the reference it would be scored against.

    Skips when the request has no usable geo fix (keeps the last good snapshot intact and its geo
    paired with its timestamp), and throttles refreshes to RISK_BASELINE_REFRESH_S to avoid a write
    on every request. A NULL baseline_at (fresh login, or detection just enabled) bypasses the
    throttle so the anchor is established immediately.
    """
    if ctx.latitude is None or ctx.longitude is None:
        return
    # A baseline seeded at login without a geo fix takes the first one it sees, so the throttle applies
    # only once a location is recorded.
    if (
        baseline.latitude is not None
        and baseline.baseline_at is not None
        and (now - baseline.baseline_at).total_seconds() < settings.RISK_BASELINE_REFRESH_S
    ):
        return
    Session.objects.filter(session_key=session_key).update(
        latitude=ctx.latitude,
        longitude=ctx.longitude,
        country_code=ctx.country_code,
        ua_signature=ctx.ua_signature,
        baseline_at=now,
    )


def seed_baseline(request: HttpRequest) -> None:
    """Record the request that authenticated as the session's baseline.

    The login request is the one request known to come from the account owner. Without this, the first
    request to arrive on a new session sets the baseline, whoever sends it. Replaces any earlier
    baseline, so a re-login after an ended session starts from the real location. A request with no
    geo fix and no user agent leaves the baseline empty, and the first low-risk request sets it.
    """
    session_key = request.session.session_key
    if not session_key:
        return
    ctx = current_request_context(request)
    has_signal = ctx.latitude is not None or ctx.ua_signature is not None
    Session.objects.filter(session_key=session_key).update(
        latitude=ctx.latitude,
        longitude=ctx.longitude,
        country_code=ctx.country_code,
        ua_signature=ctx.ua_signature,
        baseline_at=timezone.now() if has_signal else None,
    )


def _risk_signature(tier: RiskTier, signals: set[RiskSignal], action: RiskAction) -> str:
    """Identity of an anomaly and the response to it, for dedup purposes: its tier, the set of signals
    that produced it, and the action taken. An escalation (new/added signal, higher tier) or a new action
    is a new incident; the same signals flapping is not."""
    return f"{tier.name}:{','.join(sorted(signal.value for signal in signals))}:{action.value}"


def _should_emit_risk(session_key: str, tier: RiskTier, signals: set[RiskSignal], action: RiskAction) -> bool:
    """Dedup gate. A flagged session is re-scored on every request, so without this one persistent
    anomaly emits telemetry on every request and buries itself in repeats."""
    return _claim_once(f"session_risk_emit:{session_public_id(session_key)}:{_risk_signature(tier, signals, action)}")


def _claim_once(key: str) -> bool:
    """True for exactly one caller per key until the entry expires.

    The marker lives in the shared cache rather than on the session: parallel requests each hold their
    own copy of the session and would all read a marker there as unset before any of them wrote it,
    so a burst would pass once per request anyway. `cache.add` is atomic, so exactly one request in a
    burst wins and the rest stay quiet until the entry expires. Callers key by the session's derived
    public id so a live session key never reaches the cache. Never touches the baseline, so detection
    is unaffected: the request is still scored the same next time.
    """
    global _consecutive_cache_failures
    try:
        allowed = bool(cache.add(key, 1, timeout=int(settings.RISK_REEMIT_COOLDOWN_S)))
    except Exception:
        # Fail open at first, since duplicates beat missing events, but only briefly: with the gate
        # gone every request on every flagged session would emit an event and a traceback, which is
        # the storm the gate exists to prevent. Past the limit, go quiet until the cache recovers.
        _consecutive_cache_failures += 1
        if _consecutive_cache_failures <= _CACHE_FAILURE_EMIT_LIMIT:
            logger.exception("session_risk dedup cache unavailable")
            return True
        return False
    _consecutive_cache_failures = 0
    return allowed


def action_for(tier: RiskTier, flags: RiskFlags, *, is_staff: bool) -> RiskAction:
    # A staff session can read every customer's data, so any anomaly ends it. It does not wait for the
    # cross-axis corroboration that tier_for requires, because a caller can replay the recorded user agent.
    if flags.session_end and (tier == RiskTier.HIGH or (is_staff and tier != RiskTier.NONE)):
        return RiskAction.SESSION_ENDED
    if tier >= RiskTier.MEDIUM and flags.step_up:
        # Step-up is a side effect gated elsewhere; the middleware does not short-circuit on it. This
        # also catches a HIGH detection when session_end is off but step_up is on (graceful degradation).
        return RiskAction.STEP_UP
    return RiskAction.NONE


def _record_enforcement(action: RiskAction, tier: RiskTier, signals: set[RiskSignal], *, is_staff: bool) -> None:
    client = posthoganalytics.default_client
    if client is None:
        return
    try:
        client.metrics.count(
            "session_risk.enforcements",
            1,
            attributes={
                "action": action.value,
                "tier": tier.name,
                "staff": is_staff,
                "signals": ",".join(sorted(signal.value for signal in signals)),
            },
        )
    except Exception:
        logger.warning("session_risk enforcement metric failed", action=action.value)


def evaluate_session_risk(request: HttpRequest) -> RiskTier:
    """Per-request risk orchestrator. Returns the *effective* tier the middleware should act on.

    Report-only by default: emits `session_risk_detected` telemetry for any non-NONE tier when
    detection is on, and only returns HIGH (to end the session) or sets `step_up_required` when the
    corresponding flag is on. The master `detection` flag gates everything — off ⇒ silent NONE.
    Staff sessions skip the flags and end on any non-NONE tier.
    """
    user = request.user
    if not isinstance(user, User) or not user.is_authenticated:
        return RiskTier.NONE
    if BACKEND_SESSION_KEY not in request.session:
        return RiskTier.NONE
    session_key = request.session.session_key
    if not session_key:
        return RiskTier.NONE
    if is_impersonated_session(request):
        return RiskTier.NONE

    # Only on PostHog Cloud. A self-hosted install sends this telemetry to PostHog's own project, so its
    # staff keep the flag rollout like every other user there.
    staff_rule = user.is_staff and is_cloud()
    flags = STAFF_RISK_FLAGS if staff_rule else risk_flags(user)
    if not flags.detection:
        return RiskTier.NONE

    baseline = _baseline_for_session(request.session, session_key)
    if baseline is None:
        return RiskTier.NONE

    ctx = current_request_context(request)
    now = timezone.now()
    signals = evaluate_signals(baseline, ctx, now=now)
    tier = tier_for(signals, device_comparable=baseline.ua_signature is not None)
    if tier == RiskTier.NONE:
        # Low-risk request: roll the known-good baseline forward (or establish it when NULL). A
        # suspicious request never reaches here, so it can't poison the reference it's scored against.
        advance_baseline(session_key, baseline, ctx, now=now)
        return RiskTier.NONE

    action = action_for(tier, flags, is_staff=staff_rule)
    effective = RiskTier.HIGH if action == RiskAction.SESSION_ENDED else RiskTier.NONE

    # `effective` is computed above and returned regardless, so session-end is never suppressed.
    should_emit = _should_emit_risk(session_key, tier, signals, action)

    # Enforcement is independent of the telemetry dedup: apply step-up whenever it is needed and not
    # already set, even when the identical anomaly's telemetry is being deduped. Otherwise enabling
    # step-up mid-session would leave an already-flagged session unenforced until the cooldown expires.
    set_step_up = action == RiskAction.STEP_UP and not request.session.get(settings.SESSION_STEP_UP_REQUIRED_KEY)
    if set_step_up:
        request.session[settings.SESSION_STEP_UP_REQUIRED_KEY] = True
        # Persist now rather than relying on SessionMiddleware, which skips save() on a 5xx response —
        # otherwise a server error here would drop the step-up requirement.
        request.session.save()

    # Count each session once per action. Concurrent requests can each hold a copy of the session from
    # before the flush or the step-up save, so the claim has to be atomic in the shared cache.
    acted = action == RiskAction.SESSION_ENDED or set_step_up
    if acted and _claim_once(f"session_risk_enforced:{session_public_id(session_key)}:{action.value}"):
        _record_enforcement(action, tier, signals, is_staff=user.is_staff)

    if should_emit:
        properties: dict[str, Any] = {
            "signals": sorted(signal.value for signal in signals),
            "tier": tier.name,
            "enforced": action != RiskAction.NONE,
            "action": action.value,
            # Security alerting filters on this. The `is_staff` person property is set client-side and can be stale.
            "is_staff": user.is_staff,
            # The id the login sessions API lists and revokes by. The session key itself is a credential.
            "session_public_id": str(session_public_id(session_key)),
        }
        if ctx.ip:
            # Server-side capture otherwise records this server's egress address as `$ip`. Ingestion
            # keeps an explicit `$ip` and still drops it for teams that anonymize IPs.
            properties["$ip"] = ctx.ip
        if RiskSignal.UA_CHANGE in signals:
            # A session is one cookie in one browser, so the device signature should not move within
            # it. Record which way it moved, so the volume can be attributed to a real cause — a
            # desktop-mode toggle flipping all three components at once, a request arriving with no
            # header — rather than guessed at. Family-level only, the same values already stored on
            # the session row: no versions, nothing that identifies a device.
            properties["ua_from"] = baseline.ua_signature
            properties["ua_to"] = ctx.ua_signature or MISSING_UA

        # Telemetry must never break the request: a capture failure here would otherwise 500 an
        # otherwise-valid authenticated request from the request-phase middleware.
        try:
            posthoganalytics.capture(
                distinct_id=str(user.distinct_id),
                event="session_risk_detected",
                properties=properties,
            )
        except Exception:
            logger.exception("session_risk telemetry capture failed")

    return effective
