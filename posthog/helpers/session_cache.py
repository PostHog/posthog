"""
Hybrid session-cache storage to avoid race conditions when concurrent requests overwrite session data.
"""

from typing import Any, Optional

from django.conf import settings
from django.contrib.sessions.backends.base import SessionBase
from django.core.cache import cache

from posthog.session.keys import hashed_session_key


class SessionCache:
    """
    Store temporary data in cache (keyed by session ID) to survive concurrent session saves.

    Use this when multiple concurrent requests might overwrite session changes.
    """

    CACHE_KEY_PREFIX = "session_cache"

    def __init__(self, session: SessionBase):
        self.session = session
        self.session_key = session.session_key

    def _cache_keys(self, key: str) -> list[str]:
        """The cache key in use, then the key of the other form. Pods agree on the form in use while
        `SESSION_STORE_HASHED_KEYS` has one value, and a pod on older code only knows the session key."""
        digest_part = hashed_session_key(self.session_key) if self.session_key else None
        keys = [f"{self.CACHE_KEY_PREFIX}:{digest_part}:{key}", f"{self.CACHE_KEY_PREFIX}:{self.session_key}:{key}"]
        return keys if settings.SESSION_STORE_HASHED_KEYS else keys[::-1]

    def set(
        self,
        key: str,
        value: Any,
        timeout: Optional[int] = None,
        store_in_session: bool = True,
    ) -> None:
        """Store value in cache (and optionally session)."""
        in_use, other = self._cache_keys(key)
        cache.set(in_use, value, timeout=timeout)
        # A pod with the other value of the setting can have written an older value there.
        cache.delete(other)

        if store_in_session:
            self.session[key] = value

    def _cached(self, key: str) -> Any:
        for cache_key in self._cache_keys(key):
            value = cache.get(cache_key)
            if value is not None:
                return value
        return None

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve value (checks cache first, then session)."""
        value = self._cached(key)
        if value is not None:
            return value

        return self.session.get(key, default)

    def delete(self, key: str) -> None:
        cache.delete_many(self._cache_keys(key))
        self.session.pop(key, None)

    def exists(self, key: str) -> bool:
        if self._cached(key) is not None:
            return True

        return key in self.session
