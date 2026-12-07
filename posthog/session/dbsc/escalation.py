import time
import hashlib

from django.core.cache import BaseCache, caches

import structlog

from posthog.session.dbsc.cookies import COOKIE_MAX_AGE_SECONDS

logger = structlog.get_logger(__name__)

# A browser that holds the key follows the bounce and refreshes, which resets the count.
# So its bounces stop well before this.
SOFT_REFUSAL_LIMIT = 20
WINDOW_SECONDS = COOKIE_MAX_AGE_SECONDS
# Shorter than a bound-cookie lifetime, so a cookie copy is ended before the device's next refresh resets the strike.
STRIKE_WINDOW_SECONDS = 5 * 60
_STRIKE_TTL_SECONDS = 60 * 60
_HEALTHY_KEY = "dbsc_refresh_healthy"
_COUNT_PREFIX = "dbsc_soft_refusals:"
_STRIKE_PREFIX = "dbsc_strike:"


def _store() -> BaseCache:
    return caches["dbsc_challenges"]


def _binding_key(prefix: str, binding_id: str) -> str:
    return prefix + hashlib.sha256(binding_id.encode()).hexdigest()


def mark_refreshed(binding_id: str) -> None:
    """A successful refresh proves the device holds the key, so earlier refusals for its binding stop counting."""
    try:
        store = _store()
        store.set(_HEALTHY_KEY, True, WINDOW_SECONDS)
        store.delete_many([_binding_key(_COUNT_PREFIX, binding_id), _binding_key(_STRIKE_PREFIX, binding_id)])
    except Exception:
        logger.warning("dbsc_refresh_health_unwritable", exc_info=True)


def is_repeated(binding_id: str) -> bool:
    """Whether bounces continue while other browsers refresh.

    The headers that ask for a bounce come from the client, so only repetition separates a cookie copy
    from a browser that could not refresh. While no refresh succeeds anywhere, our refresh endpoint is the likely cause.
    """
    try:
        store = _store()
        if not store.get(_HEALTHY_KEY):
            return False
        key = _binding_key(_COUNT_PREFIX, binding_id)
        store.add(key, 0, WINDOW_SECONDS)
        return store.incr(key) > SOFT_REFUSAL_LIMIT
    except Exception:
        logger.warning("dbsc_refusal_count_unavailable", exc_info=True)
        return False


def within_first_strike(binding_id: str) -> bool:
    """Whether a refusal that would end the session waits, because the device may still recover.

    Chrome sends no Secure-Session-Skipped header after a transient signing failure, so such a request
    looks the same as a cookie copy until the failure outlasts the window.
    """
    try:
        store = _store()
        key = _binding_key(_STRIKE_PREFIX, binding_id)
        store.add(key, time.time(), _STRIKE_TTL_SECONDS)
        started_at = store.get(key)
        return not isinstance(started_at, int | float) or time.time() - started_at < STRIKE_WINDOW_SECONDS
    except Exception:
        # Waiting answers without data, which is safe while the cache cannot tell how long the failure lasted.
        logger.warning("dbsc_strike_unavailable", exc_info=True)
        return True
