from typing import Any

from django.test import SimpleTestCase

from django_redis.serializers.base import BaseSerializer
from django_redis.serializers.json import JSONSerializer
from django_redis.serializers.pickle import PickleSerializer
from parameterized import parameterized

from posthog.caching.pickle_to_json_serializer import PickleToJSONSerializer
from posthog.caching.zstd_compressor import ZSTD_FRAME_MAGIC

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


PROVISIONING_VALUES: list[tuple[str, Any]] = [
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


class TestPickleToJSONSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{value_name}_{writer.__name__}", writer, value)
            for writer in (PickleSerializer, JSONSerializer)
            for value_name, value in PROVISIONING_VALUES
        ]
    )
    def test_reads_values_the_pickle_and_json_serializers_wrote(
        self, _name: str, writer: type[BaseSerializer], value: Any
    ) -> None:
        written = writer({}).dumps(value)

        self.assertEqual(PickleToJSONSerializer({}).loads(written), value)

    @parameterized.expand(
        [
            ("planted_pickle", PickleSerializer({}).dumps(_RunsCodeWhenLoaded())),
            ("planted_pickle_without_marker", PickleSerializer({"PICKLE_VERSION": 0}).dumps(_RunsCodeWhenLoaded())),
            ("empty", b""),
            ("undecompressed_zstd_frame", ZSTD_FRAME_MAGIC + b"\x00corrupt"),
        ]
    )
    def test_refuses_a_value_that_is_not_plain_data(self, _name: str, payload: bytes) -> None:
        LOADED_CALLS.clear()

        with self.assertRaises(ValueError):
            PickleToJSONSerializer({}).loads(payload)
        self.assertEqual(LOADED_CALLS, [])
