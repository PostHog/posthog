from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from unittest.mock import patch

from django.conf import settings
from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from django_redis.cache import RedisCache
from django_redis.client import DefaultClient
from django_redis.serializers.pickle import PickleSerializer
from parameterized import parameterized

from posthog.caching.refused_value_client import decode_cached_value, encode_cached_value
from posthog.caching.signed_pickle_serializer import CACHE_VALUE_SIGNATURE_COUNTER
from posthog.caching.zstd_compressor import ZSTD_FRAME_MAGIC
from posthog.test.lagging_redis_reader import unique_key_prefix

LOADED_CALLS: list[str] = []

SIGNED_SERIALIZER = "posthog.caching.signed_pickle_serializer.SignedPickleSerializer"
PLAIN_DATA_SERIALIZER = "posthog.caching.plain_data_pickle_serializer.PlainDataPickleSerializer"
OBJECT_VALUE = {"at": datetime(2026, 12, 8, tzinfo=UTC)}


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


@contextmanager
def _cache(serializer: str = SIGNED_SERIALIZER, require_signed_objects: bool = True) -> Iterator[RedisCache]:
    config = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.REDIS_URL,
        "KEY_PREFIX": unique_key_prefix("refused-value"),
        "OPTIONS": {
            "CLIENT_CLASS": "posthog.caching.refused_value_client.RefusedValueAsMissClient",
            "SERIALIZER": serializer,
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
        },
    }
    with override_settings(
        CACHES={**settings.CACHES, "under_test": config},
        CACHE_SIGNING_KEYS=["new-key"],
        CACHE_REQUIRE_SIGNED_OBJECTS=require_signed_objects,
    ):
        cache = caches["under_test"]
        assert isinstance(cache, RedisCache)
        try:
            yield cache
        finally:
            cache.delete_pattern("*")


def _raw(cache: RedisCache, key: str) -> bytes | None:
    return cache.client.get_client(write=True).get(cache.make_key(key))


def _plant(cache: RedisCache, key: str, raw_value: bytes) -> None:
    cache.client.get_client(write=True).set(cache.make_key(key), raw_value)


@contextmanager
def _signed_cache_with_planted_value() -> Iterator[RedisCache]:
    with _cache() as cache:
        cache.set("kept", {"count": 3})
        _plant(cache, "planted", PickleSerializer({}).dumps(_RunsCodeWhenLoaded()))
        yield cache


def _write_with_set(cache: RedisCache) -> None:
    cache.set("written", OBJECT_VALUE)


def _write_with_set_many(cache: RedisCache) -> None:
    cache.set_many({"written": OBJECT_VALUE, "other": OBJECT_VALUE})


def _write_with_add(cache: RedisCache) -> None:
    cache.add("written", OBJECT_VALUE)


def _write_with_get_or_set(cache: RedisCache) -> None:
    cache.get_or_set("written", OBJECT_VALUE)


class TestRefusedValueAsMissClient(SimpleTestCase):
    def setUp(self) -> None:
        LOADED_CALLS.clear()

    @override_settings(USE_REDIS_COMPRESSION=True)
    def test_old_and_new_clients_share_compressed_entries_during_rollout(self) -> None:
        with _cache(require_signed_objects=False) as cache:
            legacy = DefaultClient(
                settings.REDIS_URL,
                {"OPTIONS": {"COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor"}},
                cache,
            )
            value = {**OBJECT_VALUE, "payload": "x" * 1024}
            legacy.set("old", value)
            self.assertTrue((_raw(cache, "old") or b"").startswith(ZSTD_FRAME_MAGIC))
            self.assertEqual(cache.get("old"), value)
            cache.set("new", value)
            self.assertTrue((_raw(cache, "new") or b"").startswith(ZSTD_FRAME_MAGIC))
            self.assertEqual(legacy.get("new"), value)

    def test_get_returns_the_default_for_a_refused_value_and_lets_get_or_set_replace_it(self) -> None:
        with _signed_cache_with_planted_value() as cache:
            self.assertEqual(cache.get("planted", "fallback"), "fallback")
            self.assertFalse(cache.has_key("planted"))
            self.assertEqual(cache.get_or_set("planted", "recomputed"), "recomputed")
            self.assertEqual(cache.get("planted"), "recomputed")
        self.assertEqual(LOADED_CALLS, [])

    def test_delete_if_unchanged_keeps_a_value_that_was_replaced_after_the_read(self) -> None:
        with _signed_cache_with_planted_value() as cache:
            cache.client.delete_if_unchanged(cache.make_key("kept"), b"bytes-read-before-the-replace")
            self.assertEqual(cache.get("kept"), {"count": 3})

    def test_get_many_leaves_out_and_evicts_only_the_refused_value_in_one_read(self) -> None:
        with _signed_cache_with_planted_value() as cache:
            with patch.object(cache.client, "get", side_effect=AssertionError("unexpected single-key read")):
                self.assertEqual(cache.get_many(["kept", "planted", "absent"]), {"kept": {"count": 3}})
            self.assertFalse(cache.has_key("planted"))
            self.assertTrue(cache.has_key("kept"))
        self.assertEqual(LOADED_CALLS, [])

    @parameterized.expand(
        [
            ("set", _write_with_set),
            ("set_many", _write_with_set_many),
            ("add", _write_with_add),
            ("get_or_set", _write_with_get_or_set),
        ]
    )
    def test_a_value_loads_only_under_the_key_it_was_written_for(
        self, _name: str, write: Callable[[RedisCache], None]
    ) -> None:
        with _cache() as cache:
            write(cache)
            written = _raw(cache, "written")
            assert written is not None
            _plant(cache, "copied", written)

            self.assertEqual(cache.get("written"), OBJECT_VALUE)
            self.assertEqual(cache.get_many(["written", "copied"]), {"written": OBJECT_VALUE})
            self.assertIsNone(_raw(cache, "copied"))

    @parameterized.expand(
        [
            ("str", '{"flags": []}', PickleSerializer({}).dumps('{"flags": []}')),
            ("bytes", b"raw", PickleSerializer({}).dumps(b"raw")),
            ("int", 7, b"7"),
            ("bool", True, PickleSerializer({}).dumps(True)),
            ("float", 0.25, PickleSerializer({}).dumps(0.25)),
            ("none", None, PickleSerializer({}).dumps(None)),
        ]
    )
    def test_scalars_keep_the_plain_bytes_in_redis(self, _name: str, value: Any, expected_raw: bytes) -> None:
        with _cache() as cache:
            cache.set("scalar", value)
            self.assertEqual(_raw(cache, "scalar"), expected_raw)
            self.assertEqual(cache.get("scalar", "absent"), value)

    def test_a_serializer_without_key_binding_round_trips(self) -> None:
        with _cache(PLAIN_DATA_SERIALIZER) as cache:
            cache.set_many({"a": {"count": 3}, "b": [1, 2]})
            self.assertEqual(_raw(cache, "a"), PickleSerializer({}).dumps({"count": 3}))
            self.assertEqual(cache.get_many(["a", "b"]), {"a": {"count": 3}, "b": [1, 2]})

    def test_raw_reads_and_writes_of_an_object_value_use_the_key_bound_encoding(self) -> None:
        bad_signature = CACHE_VALUE_SIGNATURE_COUNTER.labels(outcome="bad_signature")
        with _cache() as cache:
            cache.set("read", OBJECT_VALUE)
            before = bad_signature._value.get()
            raw = _raw(cache, "read")
            assert raw is not None
            self.assertEqual(decode_cached_value(cache.client, raw, cache.make_key("read")), OBJECT_VALUE)
            self.assertEqual(bad_signature._value.get(), before)

            encoded = encode_cached_value(cache.client, OBJECT_VALUE, cache.make_key("written"))
            assert isinstance(encoded, bytes)
            _plant(cache, "written", encoded)
            self.assertEqual(cache.get("written", "absent"), OBJECT_VALUE)
