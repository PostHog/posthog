from typing import Any

import structlog
from django_redis.cache import RedisCache

logger = structlog.get_logger(__name__)


class PlainDataRedisCache(RedisCache):
    def get(self, key: Any, default: Any = None, version: int | None = None, client: Any = None) -> Any:
        try:
            return super().get(key, default, version, client)
        except ValueError:
            logger.warning("plain_data_cache_refused_value", key=key)
            self.delete(key, version=version)
            return default
