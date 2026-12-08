from typing import Any

from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from posthog.test.plain_data_redis import redis_default_and_plain_data_caches

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


class TestPlainDataRedisCache(SimpleTestCase):
    def test_a_refused_value_reads_as_a_miss_and_is_dropped(self) -> None:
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
                assert default_cache.get("planted") is None
            finally:
                default_cache.delete_pattern("*")  # type: ignore[attr-defined]
