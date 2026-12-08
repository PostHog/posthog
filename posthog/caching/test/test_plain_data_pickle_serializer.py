from typing import Any

from django.test import SimpleTestCase

from django_redis.serializers.pickle import PickleSerializer
from parameterized import parameterized

from posthog.caching.plain_data_pickle_serializer import PlainDataPickleSerializer

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


class TestPlainDataPickleSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "auth_code",
                {
                    "issued_at": "2026-12-03T00:00:00+00:00",
                    "user_id": 1,
                    "scopes": ["query:read"],
                    "path": None,
                    "consent_required": True,
                    "ratio": 0.5,
                },
            ),
            ("bearer_memo", False),
            ("consent_state", "pending_state_token"),
        ]
    )
    def test_reads_values_the_default_pickle_serializer_wrote(self, _name: str, value: Any) -> None:
        written = PickleSerializer({}).dumps(value)

        self.assertEqual(PlainDataPickleSerializer({}).loads(written), value)

    @parameterized.expand([("truncated", PickleSerializer({}).dumps({"a": 1})[:-3]), ("garbage", b"not a pickle")])
    def test_an_unreadable_value_raises_the_refusal_error(self, _name: str, value: bytes) -> None:
        with self.assertRaises(ValueError):
            PlainDataPickleSerializer({}).loads(value)

    def test_refuses_a_value_that_would_run_code_when_loaded(self) -> None:
        LOADED_CALLS.clear()
        planted = PickleSerializer({}).dumps(_RunsCodeWhenLoaded())

        with self.assertRaises(ValueError) as refused:
            PlainDataPickleSerializer({}).loads(planted)
        self.assertEqual(LOADED_CALLS, [])
        self.assertNotIn("_record_load", str(refused.exception))
