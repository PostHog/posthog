import json

from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from posthog.caching.hypercache_redis_cache import HYPERCACHE_DEDICATED_CACHE_ALIAS

from products.surveys.backend.models import _build_surveys_hypercache


class TestSurveysHyperCache(SimpleTestCase):
    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "surveys-shared-cache",
            },
            HYPERCACHE_DEDICATED_CACHE_ALIAS: {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "surveys-hypercache-cache",
            },
        }
    )
    def test_write_lands_on_hypercache_redis_and_shared_redis(self) -> None:
        hypercache = _build_surveys_hypercache()
        assert hypercache.cache_client is caches[HYPERCACHE_DEDICATED_CACHE_ALIAS]
        assert hypercache.secondary_cache_client is caches["default"]

        hypercache.set_cache_value_redis_only("phc_surveys_token", {"surveys": []})

        cache_key = hypercache.get_cache_key("phc_surveys_token")
        assert json.loads(caches[HYPERCACHE_DEDICATED_CACHE_ALIAS].get(cache_key)) == {"surveys": []}
        assert json.loads(caches["default"].get(cache_key)) == {"surveys": []}
