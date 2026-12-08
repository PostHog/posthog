from typing import Any

import structlog
from django_redis.cache import RedisCache

logger = structlog.get_logger(__name__)


class PlainDataRedisCache(RedisCache):
    def get(self, key: Any, default: Any = None, version: int | None = None, client: Any = None) -> Any:
        try:
            return super().get(key, default, version, client)
        except ValueError:
            # Keys can embed credentials such as a CLI device code, so the warning leaves the key out. The value is
            # left in place: a read from a lagging replica can refuse a value the primary has since replaced.
            logger.warning("plain_data_cache_refused_value")
            return default
