from typing import Any

from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle

from posthog.api.oauth.cimd import CIMDGlobalThrottle
from posthog.caching.plain_data_cache import plain_data_cache
from posthog.rate_limit import BurstRateThrottle, RestoreRequestThrottle
from posthog.test.plain_data_redis import redis_default_and_plain_data_caches

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


class TestPlainDataRedisCache(SimpleTestCase):
    def test_a_refused_value_reads_as_a_miss(self) -> None:
        LOADED_CALLS.clear()
        with override_settings(CACHES=redis_default_and_plain_data_caches("plain-data-cache")):
            default_cache = caches["default"]
            plain_data_cache = caches["plain_data"]
            try:
                default_cache.set("planted", _RunsCodeWhenLoaded())
                default_cache.get("planted")
                assert LOADED_CALLS == ["loaded"]
                LOADED_CALLS.clear()

                default_cache.set("planted", _RunsCodeWhenLoaded())
                assert plain_data_cache.get("planted", "fallback") == "fallback"
                assert LOADED_CALLS == []
            finally:
                default_cache.delete_pattern("*")  # type: ignore[attr-defined]


class TestThrottlesReadPlainData(SimpleTestCase):
    @parameterized.expand(
        [
            ("drf_anon", AnonRateThrottle),
            ("default_burst", BurstRateThrottle),
            ("cimd_global", CIMDGlobalThrottle),
            ("widget_restore_request", RestoreRequestThrottle),
        ]
    )
    def test_a_throttle_without_its_own_cache_reads_through_plain_data(
        self, _name: str, throttle: type[SimpleRateThrottle]
    ) -> None:
        assert throttle.cache is plain_data_cache
