from typing import Any

from django.conf import settings

from posthog.settings.data_stores import with_plain_data_serializer
from posthog.test.lagging_redis_reader import unique_key_prefix


def redis_default_and_plain_data_caches(name: str) -> dict[str, Any]:
    default = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.REDIS_URL,
        "KEY_PREFIX": unique_key_prefix(name),
    }
    plain_data = {
        **with_plain_data_serializer(default),
        "BACKEND": "posthog.caching.plain_data_redis_cache.PlainDataRedisCache",
    }
    return {**settings.CACHES, "default": default, "plain_data": plain_data}
