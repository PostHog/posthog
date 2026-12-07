from django.conf import settings
from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from django_redis.cache import RedisCache
from parameterized import parameterized

from posthog.settings.data_stores import provisioning_caches
from posthog.test.lagging_redis_reader import unique_key_prefix


class TestDeadlineKeyedConnectionFactory(SimpleTestCase):
    @parameterized.expand([("short_deadline_alias_first", "short_deadline"), ("provisioning_first", "provisioning")])
    def test_provisioning_keeps_its_deadlines_whichever_alias_opens_the_url_first(self, _name: str, first: str) -> None:
        default = {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": settings.REDIS_URL,
            "KEY_PREFIX": unique_key_prefix("deadlines"),
        }
        short_deadline = {**default, "OPTIONS": {"SOCKET_CONNECT_TIMEOUT": 0.2, "SOCKET_TIMEOUT": 0.2}}
        configured = {
            **settings.CACHES,
            **provisioning_caches(default, settings.REDIS_URL),
            "short_deadline": short_deadline,
        }

        with override_settings(CACHES=configured):
            for alias in (first, *({"short_deadline", "provisioning"} - {first})):
                caches[alias].get("warm")
            provisioning = caches["provisioning"]
            assert isinstance(provisioning, RedisCache)
            pool = provisioning.client.get_client(write=True).connection_pool

        self.assertEqual(
            (pool.connection_kwargs.get("socket_connect_timeout"), pool.connection_kwargs.get("socket_timeout")),
            (settings.PROVISIONING_REDIS_SOCKET_TIMEOUT_SECONDS, settings.PROVISIONING_REDIS_SOCKET_TIMEOUT_SECONDS),
        )
