from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from django.test import SimpleTestCase, override_settings

from django_redis.serializers.pickle import PickleSerializer
from parameterized import parameterized
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from posthog.caching.plain_data_pickle_serializer import CacheValueRefusedError
from posthog.caching.signed_pickle_serializer import (
    CACHE_VALUE_SIGNING_STATE_GAUGE,
    SignedPickleSerializer,
    SigningStateReport,
)

LOADED_CALLS: list[str] = []

OBJECT_VALUE = {
    "note": "hello",
    "at": datetime(2026, 12, 8, tzinfo=UTC),
    "id": UUID("00000000-0000-4000-8000-000000000001"),
}
PLAIN_DICT = {"note": "hello", "count": 3, "ratio": 0.5, "flag": True, "missing": None}


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


def _signed(keys: list[str], value: Any, context: bytes | None = None) -> bytes:
    with override_settings(CACHE_SIGNING_KEYS=keys):
        serializer = SignedPickleSerializer({})
        return serializer.dumps(value) if context is None else serializer.dumps_for_key(value, context)


def _load(value: bytes, keys: list[str], require: bool, context: bytes | None = None) -> Any:
    with override_settings(CACHE_SIGNING_KEYS=keys, CACHE_REQUIRE_SIGNED_OBJECTS=require):
        serializer = SignedPickleSerializer({})
        return serializer.loads(value) if context is None else serializer.loads_for_key(value, context)


def _counted(outcome: str) -> float:
    return REGISTRY.get_sample_value("posthog_redis_cache_value_signature_counter_total", {"outcome": outcome}) or 0.0


def _flip_tag_byte(signed: bytes) -> bytes:
    return signed[:-10] + bytes([signed[-10] ^ 1]) + signed[-9:]


class TestSignedPickleSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("str", '{"flags": []}'),
            ("bytes", b"raw"),
            ("int", 7),
            ("float", 0.25),
            ("bool", False),
            ("none", None),
        ]
    )
    def test_scalars_keep_the_plain_pickle_bytes(self, _name: str, value: Any) -> None:
        written = _signed(["new-key"], value)

        self.assertEqual(written, PickleSerializer({}).dumps(value))
        self.assertEqual(_load(written, ["new-key"], require=True), value)

    def test_writes_plain_pickle_without_keys(self) -> None:
        self.assertEqual(_signed([], OBJECT_VALUE), PickleSerializer({}).dumps(OBJECT_VALUE))

    @parameterized.expand([("unbound", None), ("bound", b"posthog:1:some-key")])
    def test_signed_object_round_trips_and_the_previous_release_reads_it(
        self, _name: str, context: bytes | None
    ) -> None:
        signed = _signed(["new-key"], OBJECT_VALUE, context)

        self.assertNotEqual(signed, PickleSerializer({}).dumps(OBJECT_VALUE))
        self.assertEqual(_load(signed, ["new-key"], require=True, context=context), OBJECT_VALUE)
        self.assertEqual(PickleSerializer({}).loads(signed), OBJECT_VALUE)

    @parameterized.expand(
        [
            ("other_key", b"posthog:1:a", b"posthog:1:b"),
            ("bound_read_unbound", b"posthog:1:a", None),
            ("unbound_read_bound", None, b"posthog:1:a"),
        ]
    )
    def test_a_value_signed_for_one_key_is_unsigned_under_another(
        self, _name: str, written_for: bytes | None, read_for: bytes | None
    ) -> None:
        bad_before = _counted("bad_signature")
        signed = _signed(["new-key"], OBJECT_VALUE, written_for)

        with self.assertRaises(CacheValueRefusedError):
            _load(signed, ["new-key"], require=True, context=read_for)
        self.assertEqual(_counted("bad_signature"), bad_before + 1)

    @parameterized.expand(
        [
            (f"{name}_{'require' if require else 'rollout'}", value, require)
            for name, value in [
                ("dict", PLAIN_DICT),
                ("list", ["a", 1, None]),
                ("tuple", ("a", 1)),
                ("set", {"a", "b"}),
            ]
            for require in (False, True)
        ]
    )
    def test_unsigned_plain_data_loads(self, _name: str, value: Any, require: bool) -> None:
        self.assertEqual(_load(PickleSerializer({}).dumps(value), ["new-key"], require), value)

    def test_rollout_mode_loads_an_unsigned_object_and_counts_it(self) -> None:
        loaded_before = _counted("unsigned_object_loaded")

        self.assertEqual(_load(PickleSerializer({}).dumps(OBJECT_VALUE), ["new-key"], require=False), OBJECT_VALUE)
        self.assertEqual(_counted("unsigned_object_loaded"), loaded_before + 1)

    def test_without_keys_every_value_loads_and_nothing_is_counted(self) -> None:
        loaded_before = _counted("unsigned_object_loaded")
        signed_elsewhere = _signed(["new-key"], OBJECT_VALUE)

        self.assertEqual(_load(PickleSerializer({}).dumps(OBJECT_VALUE), [], require=False), OBJECT_VALUE)
        self.assertEqual(_load(signed_elsewhere, [], require=False), OBJECT_VALUE)
        self.assertEqual(_counted("unsigned_object_loaded"), loaded_before)

    def test_require_mode_refuses_an_unsigned_object_without_calling_it(self) -> None:
        LOADED_CALLS.clear()
        refused_before = _counted("unsigned_object_refused")
        planted = PickleSerializer({}).dumps(_RunsCodeWhenLoaded())

        with self.assertRaises(CacheValueRefusedError):
            _load(planted, ["new-key"], require=True)
        self.assertEqual(LOADED_CALLS, [])
        self.assertEqual(_counted("unsigned_object_refused"), refused_before + 1)

    @parameterized.expand(
        [
            ("body", lambda signed: signed.replace(b"hello", b"jello")),
            ("tag", _flip_tag_byte),
            ("unknown_key", lambda signed: signed),
        ]
    )
    def test_a_bad_signature_counts_as_unsigned(self, name: str, tamper: Any) -> None:
        signing_key = "unknown-key" if name == "unknown_key" else "new-key"
        bad_before = _counted("bad_signature")
        tampered_plain = tamper(_signed([signing_key], PLAIN_DICT))
        tampered_object = tamper(_signed([signing_key], OBJECT_VALUE))

        self.assertEqual(_load(tampered_plain, ["new-key"], require=True)["count"], 3)
        with self.assertRaises(CacheValueRefusedError):
            _load(tampered_object, ["new-key"], require=True)
        self.assertEqual(_counted("bad_signature"), bad_before + 2)

    def test_rotation_verifies_old_values_and_signs_with_the_newest_key(self) -> None:
        old_value = _signed(["old-key"], OBJECT_VALUE)
        new_value = _signed(["new-key", "old-key"], OBJECT_VALUE)

        self.assertEqual(_load(old_value, ["new-key", "old-key"], require=True), OBJECT_VALUE)
        self.assertEqual(_load(new_value, ["new-key"], require=True), OBJECT_VALUE)


class TestSigningStateReport(SimpleTestCase):
    @parameterized.expand(
        [
            ("cloud_without_keys", False, False, "US", ("missing", "off"), True),
            ("cloud_with_keys", True, True, "US", ("configured", "on"), False),
            ("self_hosted_without_keys", False, False, None, ("missing", "off"), False),
        ]
    )
    def test_reports_the_state_once_per_process(
        self,
        _name: str,
        has_keys: bool,
        require: bool,
        cloud: str | None,
        labels: tuple[str, str],
        warns: bool,
    ) -> None:
        CACHE_VALUE_SIGNING_STATE_GAUGE.clear()
        report = SigningStateReport()

        with override_settings(CLOUD_DEPLOYMENT=cloud), capture_logs() as logs:
            report.report_once(has_keys, require)
            report.report_once(not has_keys, not require)

        reported = {
            (sample.labels["keys"], sample.labels["require_signed_objects"])
            for metric in CACHE_VALUE_SIGNING_STATE_GAUGE.collect()
            for sample in metric.samples
            if sample.value == 1
        }
        self.assertEqual(reported, {labels})
        self.assertEqual([log["event"] for log in logs], ["cache_signing_keys_missing"] if warns else [])
