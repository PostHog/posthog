import json
from uuid import UUID

from django.conf import settings
from django.core.cache import caches
from django.core.signing import BadSignature, TimestampSigner
from django.utils.crypto import constant_time_compare, salted_hmac

from redis.exceptions import RedisError

_CACHE_ALIAS = "scim_token_verification"
_TTL_SECONDS = 300
_KEY_SALT = "posthog.scim.token_verification.key.v1"
_PROOF_SALT = "posthog.scim.token_verification.proof.v1"


class SCIMTokenVerificationCache:
    def __init__(self, config_id: UUID, token: str, encoded_token: str) -> None:
        self._keys: dict[str, str] = {}
        if settings.SCIM_TOKEN_CACHE_SIGNING_KEYS:
            # Credential rotation and password hasher policy changes must invalidate previously cached proofs.
            credential = json.dumps(
                (str(config_id), token, encoded_token, settings.PASSWORD_HASHERS), separators=(",", ":")
            )
            self._keys = {
                salted_hmac(_KEY_SALT, credential, secret=key, algorithm="sha256").hexdigest(): key
                for key in settings.SCIM_TOKEN_CACHE_SIGNING_KEYS
            }

    @staticmethod
    def _signer(key: str) -> TimestampSigner:
        return TimestampSigner(key=key, salt=_PROOF_SALT, fallback_keys=())

    def is_verified(self) -> bool:
        if not self._keys:
            return False

        try:
            proofs = caches[_CACHE_ALIAS].get_many(self._keys)
        except (RedisError, ValueError):
            return False

        for cache_key, signing_key in self._keys.items():
            proof = proofs.get(cache_key)
            if not isinstance(proof, str):
                continue
            try:
                verified_key = self._signer(signing_key).unsign(proof, max_age=_TTL_SECONDS)
            except BadSignature:
                continue
            if constant_time_compare(cache_key, verified_key):
                return True
        return False

    def remember_verified(self) -> None:
        current = next(iter(self._keys.items()), None)
        if current is None:
            return

        cache_key, signing_key = current
        try:
            caches[_CACHE_ALIAS].set(cache_key, self._signer(signing_key).sign(cache_key), timeout=_TTL_SECONDS)
        except RedisError:
            # A Redis write failure must not reject a token that already passed verification.
            pass
