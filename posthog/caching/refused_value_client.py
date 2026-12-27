import hashlib
from collections.abc import Collection
from contextlib import suppress
from enum import Enum
from typing import Any

from django.core.cache.backends.base import DEFAULT_TIMEOUT

import structlog
from django_redis.client import DefaultClient
from django_redis.client.default import _main_exceptions
from django_redis.exceptions import CompressorError, ConnectionInterrupted
from redis import Redis

from posthog.caching.plain_data_pickle_serializer import CacheValueRefusedError
from posthog.caching.signed_pickle_serializer import KeyBoundValue, SignedPickleSerializer

logger = structlog.get_logger(__name__)

_REFUSED = object()

# Use one key so Redis Cluster can route the atomic delete to its primary.
_DELETE_IF_UNCHANGED_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class RefusedValueAsMissClient(DefaultClient):
    """Evict refused values so get_or_set and add can replace them."""

    def _context(self, key: str, version: int | None) -> bytes:
        return str(self.make_key(key, version=version)).encode()

    def decode_for_key(self, raw_value: bytes, redis_key: str) -> Any:
        if not isinstance(self._serializer, SignedPickleSerializer):
            return self.decode(raw_value)
        try:
            return int(raw_value)
        except (ValueError, TypeError):
            with suppress(CompressorError):
                raw_value = self._compressor.decompress(raw_value)
            return self._serializer.loads_for_key(raw_value, str(redis_key).encode())

    def _bound_to_key(self, value: Any, context: bytes) -> Any:
        # DefaultClient bypasses the serializer for these integers.
        stored_as_int = isinstance(value, int) and not isinstance(value, (bool, Enum))
        if stored_as_int or not isinstance(self._serializer, SignedPickleSerializer):
            return value
        return KeyBoundValue(value=value, context=context)

    def encode_for_key(self, value: Any, redis_key: str) -> bytes | int:
        return self.encode(self._bound_to_key(value, str(redis_key).encode()))

    def _key_digest(self, redis_key: str) -> str:
        return hashlib.sha256(str(redis_key).encode()).hexdigest()[:16]

    def delete_if_unchanged(self, redis_key: str, raw_value: bytes) -> None:
        try:
            self.get_client(write=True).eval(_DELETE_IF_UNCHANGED_SCRIPT, 1, redis_key, raw_value)
        except Exception:
            logger.warning("cache_value_refused_delete_failed", key_digest=self._key_digest(redis_key), exc_info=True)

    def _decode_or_evict(self, redis_key: str, raw_value: bytes) -> Any:
        try:
            return self.decode_for_key(raw_value, redis_key)
        except CacheValueRefusedError as error:
            logger.warning(
                "cache_value_refused", key_digest=self._key_digest(redis_key), refused_class=error.class_name
            )
            self.delete_if_unchanged(redis_key, raw_value)
            return _REFUSED

    def set(
        self,
        key: str,
        value: Any,
        timeout: float | None = DEFAULT_TIMEOUT,
        version: int | None = None,
        client: Redis | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> bool:
        value = self._bound_to_key(value, self._context(key, version))
        return super().set(key, value, timeout=timeout, version=version, client=client, nx=nx, xx=xx)

    def get(
        self,
        key: str,
        default: Any | None = None,
        version: int | None = None,
        client: Redis | None = None,
    ) -> Any:
        if client is None:
            client = self.get_client(write=False)
        redis_key = self.make_key(key, version=version)
        try:
            raw_value = client.get(redis_key)
        except _main_exceptions as e:
            raise ConnectionInterrupted(connection=client) from e
        if raw_value is None:
            return default
        value = self._decode_or_evict(redis_key, raw_value)
        return default if value is _REFUSED else value

    def get_many(
        self,
        keys: Collection[str],
        version: int | None = None,
        client: Redis | None = None,
    ) -> dict:
        if client is None:
            client = self.get_client(write=False)
        if not keys:
            return {}
        map_keys = {self.make_key(key, version=version): key for key in keys}
        try:
            results = client.mget(*map_keys)
        except _main_exceptions as e:
            raise ConnectionInterrupted(connection=client) from e
        values = {}
        for redis_key, raw_value in zip(map_keys, results, strict=True):
            if raw_value is None:
                continue
            value = self._decode_or_evict(redis_key, raw_value)
            if value is not _REFUSED:
                values[map_keys[redis_key]] = value
        return values


def decode_cached_value(client: DefaultClient, raw_value: bytes, redis_key: str) -> Any:
    if isinstance(client, RefusedValueAsMissClient):
        return client.decode_for_key(raw_value, redis_key)
    return client.decode(raw_value)


def encode_cached_value(client: DefaultClient, value: Any, redis_key: str) -> bytes | int:
    if isinstance(client, RefusedValueAsMissClient):
        return client.encode_for_key(value, redis_key)
    return client.encode(value)
