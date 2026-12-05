import json
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.core.cache import caches
from django.db import transaction

from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

_CACHE_ALIAS = "scim_token_verification"
_CACHE_ERRORS = (RedisError, ConnectionInterrupted, OSError)
SCIM_TOKEN_VERIFICATION_TTL_SECONDS = 300


def _cache_key(config_id: UUID, encoded_token: str) -> str:
    credential = json.dumps((encoded_token, settings.PASSWORD_HASHERS), separators=(",", ":"))
    return f"v2:{config_id}:{sha256(credential.encode()).hexdigest()}"


def evict_scim_token_verification(config_id: UUID, encoded_token: str | None, *, using: str | None = None) -> None:
    if not encoded_token:
        return

    key = _cache_key(config_id, encoded_token)

    def evict() -> None:
        try:
            caches[_CACHE_ALIAS].delete(key)
        except _CACHE_ERRORS:
            # Requests still resolve the live credential before reading the cache.
            pass

    transaction.on_commit(evict, using=using)


class SCIMTokenVerificationCache:
    def __init__(self, config_id: UUID, encoded_token: str) -> None:
        self._cache_key = _cache_key(config_id, encoded_token)

    def get(self) -> str | None:
        try:
            digest = caches[_CACHE_ALIAS].get(self._cache_key)
        except (*_CACHE_ERRORS, ValueError, RecursionError):
            return None
        return digest if isinstance(digest, str) and digest.isascii() else None

    def set(self, digest: str) -> None:
        try:
            caches[_CACHE_ALIAS].set(self._cache_key, digest, timeout=SCIM_TOKEN_VERIFICATION_TTL_SECONDS)
        except _CACHE_ERRORS:
            # A Redis write failure must not reject a token that already passed verification.
            pass
