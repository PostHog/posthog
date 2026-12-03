import hmac
import hashlib
import secrets

from django.conf import settings
from django.core.cache import BaseCache, caches
from django.core.signing import BadSignature, TimestampSigner

import structlog

logger = structlog.get_logger(__name__)

# A refresh that waited longer than this asks for a new challenge, so a captured proof goes stale.
CHALLENGE_TTL_SECONDS = 5 * 60
_SALT = "posthog.dbsc.challenge"
_USED_PREFIX = "dbsc_challenge_used:"


def _store() -> BaseCache:
    return caches["dbsc_challenges"]


def _signer() -> TimestampSigner:
    keys: list[str | bytes] = list(settings.DBSC_COOKIE_SIGNING_KEYS)
    return TimestampSigner(key=keys[0], fallback_keys=keys[1:], salt=_SALT)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def registration_subject(offer_id: str) -> str:
    return f"offer:{offer_id}"


def refresh_subject(binding_id: str) -> str:
    return f"binding:{binding_id}"


def issue_challenge(subject: str, ttl_seconds: int = CHALLENGE_TTL_SECONDS) -> str:
    """Signed instead of stored, so that a refresh still verifies while the cache is down.

    It is bound to an offer or binding id, because the response to a login has no session key yet.
    """
    return _signer().sign(f"{ttl_seconds}:{secrets.token_urlsafe(16)}:{_digest(subject)}")


def consume_challenge(subject: str, challenge: str) -> bool:
    ttl_text = challenge.split(":", 1)[0]
    if not ttl_text.isascii() or not ttl_text.isdigit():
        return False
    try:
        # The TTL is part of the signed value, so a caller cannot extend it.
        value = _signer().unsign(challenge, max_age=int(ttl_text))
    except BadSignature:
        return False
    ttl, _nonce, subject_digest = value.split(":", 2)
    if not hmac.compare_digest(subject_digest, _digest(subject)):
        return False
    try:
        # Only one of two concurrent requests with the same proof adds the key.
        return bool(_store().add(_USED_PREFIX + _digest(challenge), True, int(ttl)))
    except Exception:
        # A proof replayed during a cache outage gets one more bound cookie for the same device key.
        # Refusing it would instead lock every enforced session out until the cache comes back.
        logger.warning("dbsc_challenge_replay_check_unavailable", exc_info=True)
        return True
