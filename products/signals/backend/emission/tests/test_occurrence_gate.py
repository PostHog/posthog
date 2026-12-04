from datetime import timedelta
from typing import Any

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized

from products.signals.backend.emission.occurrence_gate import (
    HOLD_MAX_AGE,
    OccurrenceMinimums,
    apply_occurrence_gate,
    complete_occurrence_gate,
    meets_minimums,
    minimums_from_config,
)
from products.signals.backend.emission.registry import OccurrenceFields
from products.signals.backend.emission.sentry_issues import SENTRY_CONFIG
from products.signals.backend.models import SignalHeldRecord

FIELDS = OccurrenceFields(id_field="id", event_count_field="count", user_count_field="user_count")


@pytest.mark.parametrize(
    "record,minimums,expected",
    [
        ({"count": "12", "user_count": 3}, OccurrenceMinimums(min_event_count=10), True),
        ({"count": "9", "user_count": 30}, OccurrenceMinimums(min_event_count=10), False),
        ({"count": 50, "user_count": 2}, OccurrenceMinimums(min_event_count=10, min_user_count=3), False),
        ({"count": None, "user_count": None}, OccurrenceMinimums(min_user_count=1), False),
        ({"count": "not a number"}, OccurrenceMinimums(min_event_count=1), False),
        ({}, OccurrenceMinimums(), True),
    ],
)
def test_meets_minimums(record: dict[str, Any], minimums: OccurrenceMinimums, expected: bool) -> None:
    assert meets_minimums(record, FIELDS, minimums) is expected


@pytest.mark.parametrize(
    "source_config,expected",
    [
        ({"min_event_count": 10, "min_user_count": 2}, OccurrenceMinimums(min_event_count=10, min_user_count=2)),
        ({"min_event_count": 0, "min_user_count": "5"}, OccurrenceMinimums()),
        (None, OccurrenceMinimums()),
    ],
)
def test_minimums_ignore_values_the_api_would_reject(source_config: Any, expected: OccurrenceMinimums) -> None:
    assert minimums_from_config(source_config) == expected


class TestOccurrenceGate(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The warehouse table, keyed by issue id. The fetcher stands in for the HogQL read and returns only
        # the open issues, as the source's where clause does.
        self.warehouse: dict[str, dict[str, Any]] = {}
        self.config = SENTRY_CONFIG.model_copy(update={"record_fetcher": self._fetch})
        flag = patch("posthoganalytics.feature_enabled", return_value=True)
        flag.start()
        self.addCleanup(flag.stop)

    def _fetch(self, _team, _config, context: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self.warehouse[source_id]
            for source_id in context["source_ids"]
            if source_id in self.warehouse and self.warehouse[source_id]["status"] == "unresolved"
        ]

    def _issue(self, issue_id: str, count: int, status: str = "unresolved") -> dict[str, Any]:
        self.warehouse[issue_id] = {"id": issue_id, "title": issue_id, "count": str(count), "status": status}
        return self.warehouse[issue_id]

    def _sync(self, records: list[dict[str, Any]], source_config: dict[str, Any]) -> list[str]:
        result = apply_occurrence_gate(
            self.team, self.config, records, table_name="sentry.issues", source_config=source_config, extra={}
        )
        complete_occurrence_gate(self.team, self.config, result)
        return [record["id"] for record in result.records]

    def _held(self) -> set[str]:
        return set(SignalHeldRecord.objects.for_team(self.team.id).values_list("source_id", flat=True))

    def test_held_issue_becomes_a_signal_on_a_later_sync_once_it_grows(self) -> None:
        minimum = {"min_event_count": 10}
        assert self._sync([self._issue("big", 25), self._issue("small", 2)], minimum) == ["big"]
        assert self._held() == {"small"}

        assert self._sync([], minimum) == []
        assert self._held() == {"small"}

        self._issue("small", 11)
        assert self._sync([], minimum) == ["small"]
        assert self._held() == set()

    @parameterized.expand(
        [
            ("resolved_meanwhile", {"min_event_count": 10}, "resolved", timedelta(0), [], set()),
            ("held_too_long", {"min_event_count": 10}, "unresolved", HOLD_MAX_AGE + timedelta(days=1), [], set()),
            ("minimum_removed", {}, "unresolved", timedelta(0), ["small"], set()),
            ("still_below", {"min_event_count": 10}, "unresolved", timedelta(0), [], {"small"}),
        ]
    )
    def test_held_issue_outcomes(
        self,
        _name: str,
        source_config: dict[str, Any],
        status: str,
        held_for: timedelta,
        emitted: list[str],
        held_after: set[str],
    ) -> None:
        self._sync([self._issue("small", 2)], {"min_event_count": 10})
        SignalHeldRecord.objects.for_team(self.team.id).update(held_at=timezone.now() - held_for)
        self._issue("small", 2, status=status)

        assert self._sync([], source_config) == emitted
        assert self._held() == held_after

    def test_flag_off_leaves_records_and_holds_alone(self) -> None:
        self._sync([self._issue("small", 2)], {"min_event_count": 10})

        with patch("posthoganalytics.feature_enabled", return_value=False):
            assert self._sync([self._issue("other", 1)], {"min_event_count": 10}) == ["other"]
        assert self._held() == {"small"}
