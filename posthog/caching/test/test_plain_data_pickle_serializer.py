import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from django_redis.serializers.pickle import PickleSerializer
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.caching.plain_data_pickle_serializer import PlainDataPickleSerializer, RestrictedPickleShadowSerializer

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


@dataclass(frozen=True)
class _CachedRow:
    team_id: int


def _refused_count(class_path: str) -> float:
    return REGISTRY.get_sample_value("posthog_default_cache_unpickle_refused_total", {"class_path": class_path}) or 0.0


class TestRestrictedPickleShadowSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("plain_data", {"ids": [1, 2], "name": "insight"}, None),
            (
                "allowlisted_values",
                [datetime(2026, 12, 8, tzinfo=UTC), uuid.UUID(int=7), Decimal("1.50")],
                None,
            ),
            ("zoneinfo_datetime", datetime(2026, 12, 8, tzinfo=ZoneInfo("Europe/Paris")), "builtins.getattr"),
            ("dataclass", _CachedRow(team_id=1), f"{__name__}._CachedRow"),
        ]
    )
    def test_loads_what_the_default_serializer_wrote_and_counts_refused_classes(
        self, _name: str, value: Any, refused_class_path: str | None
    ) -> None:
        written = PickleSerializer({}).dumps(value)
        before = _refused_count(refused_class_path) if refused_class_path else 0.0

        self.assertEqual(RestrictedPickleShadowSerializer({}).loads(written), value)
        if refused_class_path:
            self.assertEqual(_refused_count(refused_class_path), before + 1)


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

    def test_refuses_a_value_that_would_run_code_when_loaded(self) -> None:
        LOADED_CALLS.clear()
        planted = PickleSerializer({}).dumps(_RunsCodeWhenLoaded())

        with self.assertRaises(ValueError) as refused:
            PlainDataPickleSerializer({}).loads(planted)
        self.assertEqual(LOADED_CALLS, [])
        self.assertNotIn("_record_load", str(refused.exception))
