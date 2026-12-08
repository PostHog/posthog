"""
Hybrid session-cache storage to avoid race conditions when concurrent requests overwrite session data.
"""

from typing import Any, Optional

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

    def _get_cache_key(self, key: str) -> str:
        session_part = hashed_session_key(self.session_key) if self.session_key else None
        return f"{self.CACHE_KEY_PREFIX}:{session_part}:{key}"

    def _cache_keys(self, key: str) -> list[str]:
        # A pod on older code wrote under the session key itself. Reads and deletes cover that entry
        # too, so a value that such a pod stored is found and removed.
        return [self._get_cache_key(key), f"{self.CACHE_KEY_PREFIX}:{self.session_key}:{key}"]

    def set(
        self,
        key: str,
        value: Any,
        timeout: Optional[int] = None,
        store_in_session: bool = True,
    ) -> None:
        """Store value in cache (and optionally session)."""
        cache.set(self._get_cache_key(key), value, timeout=timeout)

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
