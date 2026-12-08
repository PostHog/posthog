from typing import cast

from django.core.cache import BaseCache, caches
from django.utils.connection import ConnectionProxy

PLAIN_DATA_CACHE_ALIAS = "plain_data"

plain_data_cache = cast(BaseCache, ConnectionProxy(caches, PLAIN_DATA_CACHE_ALIAS))
