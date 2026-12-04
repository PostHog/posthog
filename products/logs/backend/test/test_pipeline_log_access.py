import datetime as dt
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.db import transaction
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import DateRange, FilterLogicalOperator, LogsQuery, PropertyGroupFilter

from posthog.models import Team, User

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.alerts_platform.backend.facade import testing as platform_testing
from products.logs.backend import native_alerts
from products.logs.backend.alert_check_query import AlertCheckQuery, BatchedAlertCheckQuery
from products.logs.backend.anomaly_scan import TimeRange, fetch_bucket_counts
from products.logs.backend.has_logs_query_runner import team_has_logs
from products.logs.backend.natural_language_query import gather_filter_context
from products.logs.backend.pattern_diff import _first_seen_ever
from products.logs.backend.platform_hooks import logs_counts_withheld
from products.logs.backend.platform_ownership import hand_over
from products.logs.backend.series_bands import fetch_series_slot_rows
from products.logs.backend.test.volume_rollup_fixtures import insert_logs_and_rollups, log_row

_NOW = dt.datetime(2026, 3, 4, 13, 0, tzinfo=dt.UTC)
_START = dt.datetime(2026, 3, 4, 12, 0, tzinfo=dt.UTC)
_PIPELINE = "posthog-internal-hog-functions"
_APP = "pipeline-access-app"
_PATTERN = "step <*> failed"


class TestPipelineLogAccess(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        insert_logs_and_rollups(
            [
                log_row(self.team.id, _START + dt.timedelta(minutes=minute), service=service, pattern=_PATTERN)
                for service in (_PIPELINE, _APP)
                for minute in range(3)
            ]
        )

    def _alert_count(self, service: str, user: User | None) -> int:
        alert = LogsAlertConfiguration(team=self.team, filters={"serviceNames": [service]}, window_minutes=60)
        return AlertCheckQuery(team=self.team, alert=alert, date_from=_START, date_to=_NOW, user=user).execute().count

    def _anomaly_count(self, service: str, user: User | None) -> int:
        counts = fetch_bucket_counts(self.team, service, [TimeRange(start=_START, end=_NOW)], user=user)
        return sum(sum(by_bucket.values()) for by_bucket in counts.values())

    def _series_count(self, service: str, user: User | None) -> int:
        return len(fetch_series_slot_rows(self.team, service, _START, _NOW, 60, user=user))

    def _first_seen_count(self, service: str, user: User | None) -> int:
        query = LogsQuery(
            dateRange=DateRange(date_from=_START.isoformat(), date_to=_NOW.isoformat()),
            filterGroup=PropertyGroupFilter(type=FilterLogicalOperator.AND_, values=[]),
            severityLevels=[],
            serviceNames=[service],
        )
        entries = [{"pattern": {"match_patterns": [_PATTERN]}}]
        return len(_first_seen_ever(self.team, query, entries, 1, _NOW, user=user) or {})

    def _search_suggestion_count(self, service: str, user: User | None) -> int:
        date_range = DateRange(date_from=_START.isoformat(), date_to=_NOW.isoformat())
        return int(service in gather_filter_context(self.team, date_range, user).services)

    def _readers(self) -> dict[str, Callable[[str, User | None], int]]:
        return {
            "alert_check": self._alert_count,
            "anomaly_scan": self._anomaly_count,
            "series_bands": self._series_count,
            "pattern_first_seen": self._first_seen_count,
            "search_suggestions": self._search_suggestion_count,
        }

    @parameterized.expand(
        [
            (reader, access)
            for reader in ("alert_check", "anomaly_scan", "series_bands", "pattern_first_seen", "search_suggestions")
            for access in ("restricted", "granted")
        ]
    )
    @time_machine.travel(_NOW, tick=False)
    def test_reader_follows_the_callers_property_access(self, reader: str, access: PropertyAccess) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)
        read = self._readers()[reader]

        assert read(_APP, self.user) > 0
        assert (read(_PIPELINE, self.user) > 0) == (access != "restricted")
        assert (read(_PIPELINE, None) > 0) == (reader == "alert_check")

    @parameterized.expand([("restricted", False), ("granted", True)])
    def test_has_logs_of_a_pipeline_only_team_follows_property_access(
        self, access: PropertyAccess, expected: bool
    ) -> None:
        pipeline_only = Team.objects.create(organization=self.organization, name="Pipeline only")
        insert_logs_and_rollups([log_row(pipeline_only.id, _START, service=_PIPELINE, pattern=_PATTERN)])
        # The replay check fills the team-wide answer first, so a restricted reader must not reuse it.
        assert team_has_logs(pipeline_only) is True
        set_member_property_access(team=pipeline_only, membership=self.organization_membership, access=access)

        response = self.client.get(f"/api/projects/{pipeline_only.id}/logs/has_logs/")

        assert response.json() == {"hasLogs": expected}
