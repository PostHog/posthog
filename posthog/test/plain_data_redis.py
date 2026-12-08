from typing import Any

from django.conf import settings
from django.test.signals import setting_changed

from posthog.caching.plain_data_cache import PLAIN_DATA_CACHE_ALIAS
from posthog.settings.data_stores import plain_data_cache_config
from posthog.test.lagging_redis_reader import unique_key_prefix


def redis_default_and_plain_data_caches(name: str) -> dict[str, Any]:
    default = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.REDIS_URL,
        "KEY_PREFIX": unique_key_prefix(name),
    }
    return {**settings.CACHES, "default": default, "plain_data": plain_data_cache_config(default)}


def _alias_plain_data_to_an_overridden_default(*, setting: str, value: Any, **_kwargs: Any) -> None:
    # Test settings point plain_data at default's cache, as production shares default's Redis and key prefix.
    # An override of CACHES that names only default would otherwise leave every DRF throttle without its cache.
    if setting == "CACHES" and isinstance(value, dict) and "default" in value and PLAIN_DATA_CACHE_ALIAS not in value:
        value[PLAIN_DATA_CACHE_ALIAS] = value["default"]


def install_plain_data_alias_for_cache_overrides() -> None:
    setting_changed.connect(_alias_plain_data_to_an_overridden_default, dispatch_uid="plain-data-cache-override-alias")
