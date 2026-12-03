import hashlib
from typing import Literal

from django.core.cache import caches
from django.http import HttpRequest

import structlog
from prometheus_client import Counter

from posthog.models import User
from posthog.session.dbsc.decisions import Action
from posthog.session.dbsc.rollout import Mode

logger = structlog.get_logger(__name__)

RefusalReason = Literal["missing", "expired", "bad_signature", "wrong_session", "invalid_proof"]

# A browser that lost its DBSC session sends every request without the bound cookie until the session expires.
REFUSAL_LOG_INTERVAL_SECONDS = 10 * 60
_REFUSAL_LOGGED_PREFIX = "dbsc_refusal_logged:"

REGISTRATIONS_COUNTER = Counter(
    "posthog_dbsc_registrations_total",
    "DBSC registration attempts, by outcome",
    labelnames=["outcome"],
)
REFRESHES_COUNTER = Counter(
    "posthog_dbsc_refreshes_total",
    "DBSC bound-cookie refresh attempts, by outcome",
    labelnames=["outcome"],
)
# skipped="true" marks browsers that could not refresh, and cross_site="true" requests that another site started.
REFUSALS_COUNTER = Counter(
    "posthog_dbsc_refusals_total",
    "Bound sessions that arrived without a valid bound cookie, by mode, reason and action",
    labelnames=["mode", "reason", "action", "skipped", "cross_site"],
)


def record_registration(outcome: str, *, user_id: int | None) -> None:
    REGISTRATIONS_COUNTER.labels(outcome=outcome).inc()
    if outcome == "bound":
        logger.info("dbsc_registered", user_id=user_id)
    else:
        logger.info("dbsc_registration_failed", outcome=outcome, user_id=user_id)


def record_refresh(outcome: str, *, user_id: int | None) -> None:
    REFRESHES_COUNTER.labels(outcome=outcome).inc()
    if outcome not in ("refreshed", "challenged"):
        logger.info("dbsc_refresh_failed", outcome=outcome, user_id=user_id)


def _first_refusal_in_interval(binding_id: str, action: Action) -> bool:
    key = _REFUSAL_LOGGED_PREFIX + hashlib.sha256(f"{binding_id}:{action.value}".encode()).hexdigest()
    try:
        return bool(caches["dbsc_challenges"].add(key, True, REFUSAL_LOG_INTERVAL_SECONDS))
    except Exception:
        return True


def record_refusal(
    request: HttpRequest,
    user: User,
    *,
    binding_id: str,
    mode: Mode,
    reason: RefusalReason,
    action: Action,
    skipped: bool,
    cross_site: bool,
    impersonated: bool,
    escalated: bool = False,
) -> None:
    REFUSALS_COUNTER.labels(
        mode=mode.value,
        reason=reason,
        action=action.value,
        skipped=str(skipped).lower(),
        cross_site=str(cross_site).lower(),
    ).inc()
    if _first_refusal_in_interval(binding_id, action):
        logger.warning(
            "dbsc_refused",
            mode=mode.value,
            reason=reason,
            action=action.value,
            skipped=skipped,
            cross_site=cross_site,
            impersonated=impersonated,
            escalated=escalated,
            user_id=user.id,
            path=request.path,
        )
