from datetime import UTC, datetime, timedelta
from functools import partial

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events

from parameterized import parameterized

from posthog.models.utils import uuid7

from products.actions.backend.facade.testing import create_action
from products.web_analytics.backend.facade.digest_snapshots import delete_digest_snapshots_for_teams
from products.web_analytics.backend.models import WebAnalyticsDigestSnapshot
from products.web_analytics.backend.temporal.weekly_digest.activities import _snapshot_builder
from products.web_analytics.backend.temporal.weekly_digest.types import DigestBatchInput
from products.web_analytics.backend.weekly_digest import build_team_digest
from products.web_analytics.backend.weekly_digest_snapshots import (
    build_team_digest_with_snapshot,
    delete_expired_snapshots,
)

LAST_WEEK = datetime(2025, 1, 22, 10, tzinfo=UTC)
THIS_WEEK = LAST_WEEK + timedelta(days=7)


class TestWeeklyDigestSnapshots(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        visits = [
            ("2025-01-10T10:00:00Z", "/", "a.example.com", ["v1", "v2"]),
            ("2025-01-17T10:00:00Z", "/", "a.example.com", ["v1", "v2", "v3"]),
            ("2025-01-18T10:00:00Z", "/pricing", "b.example.com", ["v1"]),
            ("2025-01-24T10:00:00Z", "/", "a.example.com", ["v1", "v2", "v3", "v4"]),
            ("2025-01-25T10:00:00Z", "/pricing", "b.example.com", ["v2", "v3"]),
            ("2025-01-26T10:00:00Z", "/docs", "c.example.com", ["v4"]),
        ]
        with time_machine.travel(LAST_WEEK, tick=False):
            for distinct_id in ("v1", "v2", "v3", "v4"):
                _create_person(team_id=self.team.pk, distinct_ids=[distinct_id])
        for timestamp, path, domain, visitors in visits:
            for distinct_id in visitors:
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=timestamp,
                    properties={"$session_id": str(uuid7(timestamp)), "$pathname": path, "$referring_domain": domain},
                )
        flush_persons_and_events()

    def _runner_digest(self, at: datetime) -> dict:
        with time_machine.travel(at, tick=False):
            return build_team_digest(self.team, bypass_warehouse_access_control=True, probe_sessions=False)

    def _snapshot_digest(self, at: datetime, *, persist: bool = True) -> tuple[dict, list[str]]:
        with time_machine.travel(at, tick=False), self.capture_select_queries() as queries:
            digest = build_team_digest_with_snapshot(self.team, anchor=at, persist=persist)
        return digest, queries

    def test_the_first_week_matches_the_runners_and_is_stored(self):
        digest, _ = self._snapshot_digest(THIS_WEEK)

        assert digest == self._runner_digest(THIS_WEEK)
        snapshot = WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).get()
        assert snapshot.top_pages == {"/": 4, "/pricing": 2, "/docs": 1}
        assert snapshot.overview["visitors"] == 4

    @parameterized.expand(
        [("previous_week_stored", LAST_WEEK, False), ("other_week_stored", LAST_WEEK - timedelta(days=1), True)]
    )
    def test_a_stored_previous_week_replaces_the_comparison_scan(
        self, _name: str, stored_at: datetime, expect_previous_scan: bool
    ):
        self._snapshot_digest(stored_at)

        digest, queries = self._snapshot_digest(THIS_WEEK)

        assert digest == self._runner_digest(THIS_WEEK)
        assert any("2025-01-15 00:00:00" in query for query in queries) is expect_previous_scan

    def test_every_section_covers_the_anchored_week_when_built_later(self):
        create_action(
            team=self.team,
            name="Visited pricing",
            steps_json=[
                {"event": "$pageview", "properties": [{"key": "$pathname", "value": "/pricing", "type": "event"}]}
            ],
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="v1",
            timestamp="2025-01-22T10:00:00Z",
            properties={
                "$session_id": str(uuid7("2025-01-22T10:00:00Z")),
                "$pathname": "/pricing",
                "$referring_domain": "b.example.com",
            },
        )
        flush_persons_and_events()

        with time_machine.travel(THIS_WEEK + timedelta(days=1), tick=False):
            digest = build_team_digest_with_snapshot(self.team, anchor=THIS_WEEK, persist=False)

        assert digest["goals"][0]["conversions"] == 3
        assert digest == self._runner_digest(THIS_WEEK)

    def test_a_dry_run_stores_nothing(self):
        self._snapshot_digest(THIS_WEEK, persist=False)

        assert not WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).exists()

    def test_old_and_deleted_project_snapshots_are_removed(self):
        self._snapshot_digest(LAST_WEEK)
        self._snapshot_digest(THIS_WEEK)

        assert delete_expired_snapshots(now=LAST_WEEK + timedelta(weeks=8, days=1)) == 1
        assert WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).count() == 1
        delete_digest_snapshots_for_teams([self.team.pk])
        assert not WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).exists()


class TestSnapshotBuilderSelection(APIBaseTest):
    @parameterized.expand(
        [
            ("switch_off", None, False, None),
            ("real_run", THIS_WEEK, False, {"anchor": THIS_WEEK, "persist": True}),
            ("dry_run", THIS_WEEK, True, {"anchor": THIS_WEEK, "persist": False}),
        ]
    )
    def test_the_activity_uses_snapshots_only_with_an_anchor(self, _name, anchor, dry_run, expected_keywords):
        builder = _snapshot_builder(
            DigestBatchInput(org_ids=[], dry_run=dry_run, snapshot_anchor=anchor.isoformat() if anchor else None)
        )

        assert (builder.keywords if isinstance(builder, partial) else None) == expected_keywords
