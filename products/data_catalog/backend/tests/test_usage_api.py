from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from temporalio.service import RPCError, RPCStatusCode

from posthog.hogql.database.models import SavedQuery

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.data_catalog.backend.facade.contracts import (
    AdjustedRun,
    ChartSource,
    MetricRunCounts,
    ProposedMetric,
    SectionFailure,
    TableSource,
    TopicCluster,
    TopicCoverage,
    UncoveredGroup,
    UsageSnapshotPayload,
)
from products.data_catalog.backend.facade.enums import (
    OTHER_TOPIC,
    JudgeRelation,
    ShapeOutcome,
    UsageSection,
    UsageSnapshotStatus,
)
from products.data_catalog.backend.logic.metrics import upsert_metric
from products.data_catalog.backend.logic.usage_scan import (
    SCAN_START_FAILED_MESSAGE,
    create_usage_snapshot,
    finalize_usage_snapshot,
    teams_due_for_scan,
)
from products.data_catalog.backend.logic.usage_snapshots import (
    SCAN_STOPPED_MESSAGE,
    STALE_COMPUTING,
    ShownCharts,
    UsageReader,
    _denied_tables_and_views,
    latest_usage_snapshot,
    payload_to_json,
    shown_charts,
    visible_payload,
)
from products.data_catalog.backend.logic.usage_suggested_metrics import (
    build_suggested_metrics,
    suggested_metrics_page,
    write_suggested_metrics,
)
from products.data_catalog.backend.models import Metric, UsageSnapshot

_SNAPSHOTS = "products.data_catalog.backend.logic.usage_snapshots"
_FLAG = "products.data_catalog.backend.logic.usage_snapshots.posthoganalytics.feature_enabled"
_VIEWABLE = "products.data_catalog.backend.logic.usage_snapshots.viewable_insight_definitions"
_SCAN = "products.data_catalog.backend.logic.usage_scan"
_TEMPORAL = f"{_SCAN}.sync_connect"
_WINDOW_END = datetime(2026, 10, 26, tzinfo=UTC)
_USAGE_ENDPOINTS = [
    ("latest", "data_catalog/usage/latest/"),
    ("suggested_metrics", "data_catalog/usage/suggested_metrics/"),
    ("metric", "data_catalog/metrics/mrr/usage/"),
]


def _adjusted(metric_id: UUID, *, is_scout: bool = False, sql: str = "select count() from events") -> AdjustedRun:
    return AdjustedRun(
        metric_id=metric_id,
        read_metric_first=False,
        relation=JudgeRelation.SERVES,
        intent="weekly signups",
        sql=sql,
        reasoning="Same event and aggregate.",
        occurred_at=_WINDOW_END - timedelta(days=1),
        session_id=None,
        is_scout=is_scout,
    )


_VISIBLE = UUID("00000000-0000-0000-0000-000000000001")
_HIDDEN = UUID("00000000-0000-0000-0000-000000000002")


def _group(sql: str) -> UncoveredGroup:
    return UncoveredGroup(
        fingerprint_digest=sql,
        measure=sql,
        outcome=ShapeOutcome.UNCOVERED,
        matched_metric_id=None,
        distinct_people=2,
        built=1,
        sample_sql=sql,
        draft_name=None,
        draft_description=None,
    )


def _proposal(definition: str, charts: list[ChartSource], *, digests: list[str]) -> ProposedMetric:
    return ProposedMetric(
        name="revenue",
        description="Revenue.",
        definition=definition,
        measures=1,
        people=2,
        built=1,
        charts=charts,
        other_charts=0,
        surfaces=[],
        agents=None,
        fingerprint_digests=digests,
    )


def _counts(metric_id: UUID) -> MetricRunCounts:
    return MetricRunCounts(metric_id=metric_id, direct_runs={"web": 1}, direct_people=1, scout_runs=0)


def _topic(title: str, tables: list[str] | None) -> TopicCluster:
    return TopicCluster(
        title=title,
        description="",
        session_count=1,
        people=1,
        coverage=TopicCoverage(metric=0, table=0, nothing=0),
        tables=tables,
    )


class TestVisiblePayload(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_denied_tables_keeps_every_query", frozenset(), "select sum(amount) from billing", True),
            ("query_over_a_denied_table", frozenset({"billing"}), "select sum(amount) from billing", False),
            ("query_over_another_table", frozenset({"billing"}), "select count() from events", True),
            ("call_of_a_denied_view", frozenset({"revenue_view"}), "select * from revenue_view()", False),
            ("unparseable_query_with_denied_tables", frozenset({"billing"}), "select count( from", False),
            (
                "cut_query_with_denied_tables",
                frozenset({"billing"}),
                "select count() from events where " + "x = 1 and " * 600 + "1",
                False,
            ),
        ]
    )
    def test_reader_sees_only_visible_metrics_and_allowed_sql(
        self, _name: str, denied: frozenset[str], sql: str, kept: bool
    ) -> None:
        payload = UsageSnapshotPayload(
            metric_runs=[_counts(_VISIBLE), _counts(_HIDDEN)],
            adjusted_runs=[_adjusted(_VISIBLE, sql=sql), _adjusted(_HIDDEN)],
        )

        visible = visible_payload(
            payload, UsageReader(visible_metric_ids=frozenset({_VISIBLE}), denied_tables=denied, may_read_queries=True)
        )

        assert [counts.metric_id for counts in visible.metric_runs or []] == [_VISIBLE]
        assert [run.metric_id for run in visible.adjusted_runs or []] == ([_VISIBLE] if kept else [])

    def test_reader_does_not_see_a_source_over_a_denied_table(self) -> None:
        payload = UsageSnapshotPayload(
            table_sources=[
                TableSource(name="billing", sessions=3, people=2),
                TableSource(name="revenue_daily", sessions=2, people=1),
            ]
        )

        visible = visible_payload(
            payload,
            UsageReader(visible_metric_ids=frozenset(), denied_tables=frozenset({"billing"}), may_read_queries=True),
        )

        assert [source.name for source in visible.table_sources or []] == ["revenue_daily"]

    def test_drops_the_sections_whose_sql_it_does_not_check(self) -> None:
        sql = "select sum(amount) from billing"
        payload = UsageSnapshotPayload(uncovered=[_group(sql)], proposed_metrics=[_proposal(sql, [], digests=[sql])])

        visible = visible_payload(
            payload,
            UsageReader(visible_metric_ids=frozenset(), denied_tables=frozenset({"billing"}), may_read_queries=True),
        )

        assert (visible.uncovered, visible.proposed_metrics) == (None, None)

    @parameterized.expand(
        [
            ("open_reader", frozenset(), ["Payroll", "Signups", "Untraced", OTHER_TOPIC]),
            ("reader_denied_a_topic_table", frozenset({"billing"}), ["Signups", OTHER_TOPIC]),
            (
                "reader_denied_another_table",
                frozenset({"system.data_deletion_requests"}),
                ["Payroll", "Signups", OTHER_TOPIC],
            ),
        ]
    )
    def test_a_topic_reaches_a_reader_unless_its_sessions_read_a_denied_or_untraced_table(
        self, _name: str, denied: frozenset[str], topics: list[str]
    ) -> None:
        payload = UsageSnapshotPayload(
            topics=[
                _topic("Payroll", ["stripe.billing"]),
                _topic("Signups", []),
                _topic("Untraced", None),
                _topic(OTHER_TOPIC, None),
            ]
        )
        reader = UsageReader(visible_metric_ids=frozenset(), denied_tables=denied, may_read_queries=True)

        visible = visible_payload(payload, reader)

        assert [shown.title for shown in visible.topics or []] == topics


class TestViewableCharts(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_dashboard_access", False, set(), None),
            ("dashboard_hidden_by_its_own_rule", True, set(), None),
            ("dashboard_the_reader_may_open", True, {7}, "Growth"),
        ]
    )
    def test_reader_sees_only_charts_and_dashboards_they_may_open(
        self, _name: str, sees_dashboards: bool, viewable_dashboards: set[int], dashboard_name: str | None
    ) -> None:
        access = MagicMock()
        access.check_access_level_for_resource.return_value = sees_dashboards
        charts = [
            ChartSource(
                insight_short_id=short_id, insight_name=short_id, dashboard_id=7, dashboard_name="Growth", people=3
            )
            for short_id in ("allowed", "blocked")
        ]
        reader = UsageReader(
            visible_metric_ids=frozenset(),
            denied_tables=frozenset(),
            may_read_queries=True,
            team=MagicMock(),
            user=MagicMock(),
            user_access_control=access,
        )

        with (
            patch(_VIEWABLE, return_value={"allowed": MagicMock()}),
            patch(f"{_SNAPSHOTS}.viewable_dashboard_ids", return_value=viewable_dashboards),
        ):
            [shown] = shown_charts([ShownCharts(charts=charts, other_charts=0)], reader)

        assert [(chart.insight_short_id, chart.dashboard_name) for chart in shown.charts] == [
            ("allowed", dashboard_name)
        ]

    def test_charts_the_reader_may_not_open_leave_their_places_to_the_next_ones(self) -> None:
        access = MagicMock()
        access.check_access_level_for_resource.return_value = False
        charts = [
            ChartSource(
                insight_short_id=short_id, insight_name=short_id, dashboard_id=None, dashboard_name=None, people=3
            )
            for short_id in [f"blocked{index}" for index in range(6)] + [f"allowed{index}" for index in range(7)]
        ]
        reader = UsageReader(
            visible_metric_ids=frozenset(),
            denied_tables=frozenset(),
            may_read_queries=True,
            team=MagicMock(),
            user=MagicMock(),
            user_access_control=access,
        )

        with (
            patch(_VIEWABLE, return_value={f"allowed{index}": MagicMock() for index in range(7)}),
            patch(f"{_SNAPSHOTS}.viewable_dashboard_ids", return_value=set()),
        ):
            [shown] = shown_charts([ShownCharts(charts=charts, other_charts=3)], reader)

        assert [chart.insight_short_id for chart in shown.charts] == [f"allowed{index}" for index in range(5)]
        # Two allowed charts past the shown ones, and the three the scan did not store.
        assert shown.other_charts == 5


class TestDeniedViews(SimpleTestCase):
    @parameterized.expand(
        [
            ("same_name", "select * from revenue_view"),
            ("qualified_name_in_another_case", "select * from models.Revenue_View"),
            ("call_of_the_view", "select * from revenue_view()"),
        ]
    )
    def test_a_view_over_a_denied_table_is_denied_directly_or_through_another_view(
        self, _name: str, rollup_sql: str
    ) -> None:
        views = {
            "revenue_view": "select sum(amount) from billing",
            "revenue_rollup": rollup_sql,
            "events_view": "select count() from events",
        }
        database = MagicMock(_denied_tables={"billing"})
        database.get_view_names.return_value = list(views)
        database.get_table.side_effect = lambda name: SavedQuery(id=name, name=name, query=views[name], fields={})

        with patch(f"{_SNAPSHOTS}.Database.create_for", return_value=database):
            denied = _denied_tables_and_views(MagicMock(), MagicMock(), MagicMock())

        assert denied == {"billing", "revenue_view", "revenue_rollup"}


class TestUsageSnapshotAPI(APIBaseTest):
    def _snapshot(
        self,
        *,
        team: Team | None = None,
        snapshot_status: UsageSnapshotStatus = UsageSnapshotStatus.DONE,
        computed_at: datetime | None = _WINDOW_END,
        payload: UsageSnapshotPayload | None = None,
    ) -> UsageSnapshot:
        team = team or self.team
        return UsageSnapshot.objects.for_team(team.id).create(
            team=team,
            status=snapshot_status.value,
            window_start=_WINDOW_END - timedelta(days=28),
            window_end=_WINDOW_END,
            computed_at=computed_at,
            payload=payload_to_json(payload or UsageSnapshotPayload()),
        )

    @parameterized.expand(_USAGE_ENDPOINTS)
    def test_usage_endpoints_404_while_flag_is_off(self, _name: str, path: str) -> None:
        upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        self._snapshot()
        with patch(_FLAG, return_value=False):
            response = self.client.get(f"/api/projects/{self.team.id}/{path}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            (f"{name}_{label}", path, scopes, expected_status)
            for name, path in _USAGE_ENDPOINTS
            for label, scopes, expected_status in [
                ("catalog_scope_only", ["data_catalog:read"], status.HTTP_403_FORBIDDEN),
                ("with_query_scope", ["data_catalog:read", "query:read"], status.HTTP_200_OK),
            ]
        ]
    )
    def test_usage_endpoints_require_the_query_scope(
        self, _name: str, path: str, scopes: list[str], expected_status: int
    ) -> None:
        upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        self._snapshot()
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw_key), scopes=scopes)
        self.client.logout()

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/{path}", HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("latest", "data_catalog/usage/latest/", ("payload", "topics")),
            ("suggested_metrics", "data_catalog/usage/suggested_metrics/", ("results",)),
            ("metric", "data_catalog/metrics/mrr/usage/", ("adjusted_runs",)),
        ]
    )
    def test_usage_endpoints_show_no_query_text_to_a_member_without_query_access(
        self, _name: str, path: str, query_text_keys: tuple[str, ...]
    ) -> None:
        mrr = upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        snapshot = self._snapshot(
            payload=UsageSnapshotPayload(topics=[_topic("Signups", [])], adjusted_runs=[_adjusted(mrr.id)])
        )
        write_suggested_metrics(
            self.team.id, snapshot.id, build_suggested_metrics([_group("select count() from events")], [])
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource="query",
            resource_id=None,
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/{path}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        for key in query_text_keys:
            body = body[key]
        assert body == []

    def test_latest_returns_newest_finished_snapshot_of_the_team(self) -> None:
        url = f"/api/projects/{self.team.id}/data_catalog/usage/latest/"
        with patch(_FLAG, return_value=True):
            assert self.client.get(url).status_code == status.HTTP_404_NOT_FOUND

            self._snapshot(computed_at=_WINDOW_END - timedelta(days=7))
            newest = self._snapshot()
            self._snapshot(snapshot_status=UsageSnapshotStatus.COMPUTING, computed_at=None)
            self._snapshot(snapshot_status=UsageSnapshotStatus.ERROR, computed_at=_WINDOW_END + timedelta(days=1))
            other_team = Team.objects.create(organization=self.organization, name="Other")
            self._snapshot(team=other_team, computed_at=_WINDOW_END + timedelta(days=2))

            response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["id"] == str(newest.id)
        assert response.json()["payload"]["metric_runs"] is None
        assert {"uncovered", "proposed_metrics", "adjusted_runs"}.isdisjoint(response.json()["payload"])
        assert response.json()["hidden_topics"] == 0

    def test_suggested_metrics_returns_one_page_with_only_the_charts_the_reader_may_open(self) -> None:
        url = f"/api/projects/{self.team.id}/data_catalog/usage/suggested_metrics/"
        signup = "select count() from events where event = 'signup'"
        signup_started = "select count() from events where event = 'signup_started'"
        pageview = "select count() from events where event = 'pageview'"
        missing_chart = ChartSource(
            insight_short_id="missing", insight_name="Gone", dashboard_id=None, dashboard_name=None, people=1
        )
        with patch(_FLAG, return_value=True):
            assert self.client.get(url).status_code == status.HTTP_404_NOT_FOUND

            snapshot = self._snapshot()
            write_suggested_metrics(
                self.team.id,
                snapshot.id,
                build_suggested_metrics(
                    [_group(signup), _group(signup_started), _group(pageview)],
                    [_proposal(signup, [missing_chart], digests=[signup])],
                ),
            )
            first = self.client.get(url, {"limit": "1"})
            second = self.client.get(url, {"limit": "1", "offset": "1"})
            searched = self.client.get(url, {"limit": "1", "search": "SIGNUP"})

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert (first.json()["count"], first.json()["window_end"]) == (3, "2026-10-26T00:00:00Z")
        assert [
            (row["name"], row["measure"], row["charts"], row["other_charts"]) for row in first.json()["results"]
        ] == [("revenue", None, [], 0)]
        assert (second.json()["count"], [row["key"] for row in second.json()["results"]]) == (3, [pageview])
        assert searched.json()["count"] == 1
        assert [row["key"] for row in searched.json()["results"]] == [signup_started]

    def test_suggested_metrics_search_does_not_count_the_rows_that_it_hides_from_the_reader(self) -> None:
        snapshot = self._snapshot()
        write_suggested_metrics(
            self.team.id,
            snapshot.id,
            build_suggested_metrics(
                [_group("select sum(amount) from billing"), _group("select count() from events")], []
            ),
        )

        def count(denied_tables: frozenset[str]) -> int:
            reader = UsageReader(visible_metric_ids=frozenset(), denied_tables=denied_tables, may_read_queries=True)
            page = suggested_metrics_page(self.team.id, reader, limit=5, offset=0, search="billing")
            assert page is not None
            return page.count

        assert (count(frozenset()), count(frozenset({"billing"}))) == (1, 0)

    def test_suggested_metrics_names_the_failed_step_that_builds_the_list(self) -> None:
        self._snapshot(
            payload=UsageSnapshotPayload(
                failed_sections=[SectionFailure(section=UsageSection.UNCOVERED, reason="The scan step timed out.")]
            )
        )

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/data_catalog/usage/suggested_metrics/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (response.json()["results"], response.json()["failure_reason"]) == ([], "The scan step timed out.")

    def test_latest_counts_the_topics_that_it_hides_from_the_reader(self) -> None:
        self._snapshot(payload=UsageSnapshotPayload(topics=[_topic("Payroll", ["billing"]), _topic("Signups", [])]))
        reader = UsageReader(
            visible_metric_ids=frozenset(), denied_tables=frozenset({"billing"}), may_read_queries=True
        )

        latest = latest_usage_snapshot(self.team.id, reader)

        assert latest is not None
        assert [topic.title for topic in latest.payload.topics or []] == ["Signups"]
        assert latest.hidden_topics == 1

    def test_metric_usage_returns_only_that_metrics_slice(self) -> None:
        mrr = upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        arr = upsert_metric(team=self.team, user=self.user, name="arr", description="Annual revenue")
        self._snapshot(
            payload=UsageSnapshotPayload(
                metric_runs=[
                    MetricRunCounts(
                        metric_id=mrr.id,
                        direct_runs={"web": 3, "mcp": 5},
                        direct_people=4,
                        scout_runs=120,
                    ),
                    MetricRunCounts(
                        metric_id=arr.id,
                        direct_runs={"web": 9},
                        direct_people=1,
                        scout_runs=0,
                    ),
                ],
                adjusted_runs=[
                    _adjusted(mrr.id),
                    _adjusted(mrr.id, is_scout=True),
                    _adjusted(arr.id),
                ],
            )
        )

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/data_catalog/metrics/mrr/usage/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["runs"]["direct_runs"] == {"web": 3, "mcp": 5}
        assert body["runs"]["scout_runs"] == 120
        assert [(run["metric_id"], run["is_scout"]) for run in body["adjusted_runs"]] == [
            (str(mrr.id), False),
            (str(mrr.id), True),
        ]

    @parameterized.expand(
        [
            ("running_scan", timedelta(hours=1), "computing", ""),
            ("dead_scan", STALE_COMPUTING + timedelta(hours=1), "error", SCAN_STOPPED_MESSAGE),
        ]
    )
    def test_list_reports_a_computing_row_past_the_scan_timeout_as_error(
        self, _name: str, age: timedelta, expected_status: str, expected_message: str
    ) -> None:
        row = self._snapshot(snapshot_status=UsageSnapshotStatus.COMPUTING, computed_at=None)
        UsageSnapshot.objects.for_team(self.team.id).filter(id=row.id).update(created_at=timezone.now() - age)

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/data_catalog/usage/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [(scan["status"], scan["error_message"]) for scan in response.json()] == [
            (expected_status, expected_message)
        ]

    @parameterized.expand(
        [("denied_table", "billing", status.HTTP_404_NOT_FOUND), ("allowed_table", "events", status.HTTP_200_OK)]
    )
    @patch("products.data_catalog.backend.logic.metrics.denied_table_names", return_value={"billing"})
    @patch(f"{_SNAPSHOTS}.Database.create_for", return_value=MagicMock(_denied_tables={"billing"}))
    def test_metric_usage_404s_for_a_metric_over_a_denied_table(
        self, _name: str, table: str, expected_status: int, _create_database: MagicMock, _denied_table_names: MagicMock
    ) -> None:
        mrr = upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        Metric.objects.for_team(self.team.id).filter(pk=mrr.id).update(referenced_table_names=[table])
        self._snapshot(payload=UsageSnapshotPayload(metric_runs=[_counts(mrr.id)]))

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/data_catalog/metrics/mrr/usage/")

        assert response.status_code == expected_status, response.json()

    def test_a_partly_failed_scan_is_done_and_names_only_the_failures_a_metric_reads(self) -> None:
        upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        snapshot = self._snapshot(snapshot_status=UsageSnapshotStatus.COMPUTING, computed_at=None)
        finalize_usage_snapshot(
            self.team.id,
            snapshot.id,
            failed_sections=[
                SectionFailure(section=UsageSection.ADJUSTED_RUNS, reason="The judge timed out."),
                SectionFailure(section=UsageSection.TOPICS, reason="The embedding service is down."),
            ],
        )

        with patch(_FLAG, return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/data_catalog/metrics/mrr/usage/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["failed_sections"] == [{"section": "adjusted_runs", "reason": "The judge timed out."}]

    @parameterized.expand(
        [
            ("no_scan_running", None, timedelta(0), True, status.HTTP_202_ACCEPTED),
            ("scan_running", UsageSnapshotStatus.COMPUTING, timedelta(hours=1), True, status.HTTP_409_CONFLICT),
            ("dead_scan", UsageSnapshotStatus.COMPUTING, timedelta(hours=20), True, status.HTTP_202_ACCEPTED),
            (
                "scan_in_the_last_hour",
                UsageSnapshotStatus.DONE,
                timedelta(minutes=30),
                True,
                status.HTTP_429_TOO_MANY_REQUESTS,
            ),
            ("scan_over_an_hour_ago", UsageSnapshotStatus.DONE, timedelta(hours=2), True, status.HTTP_202_ACCEPTED),
            ("no_ai_consent", None, timedelta(0), False, status.HTTP_403_FORBIDDEN),
            (
                "scan_that_never_started_in_the_last_hour",
                UsageSnapshotStatus.ERROR,
                timedelta(minutes=30),
                True,
                status.HTTP_202_ACCEPTED,
                SCAN_START_FAILED_MESSAGE,
            ),
        ]
    )
    @time_machine.travel("2026-10-26T12:00:00Z", tick=False)
    def test_recompute_starts_one_scan_at_a_time(
        self,
        _name: str,
        existing_status: UsageSnapshotStatus | None,
        existing_age: timedelta,
        ai_approved: bool,
        expected_status: int,
        existing_error: str = "",
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save()
        if existing_status is not None:
            existing = self._snapshot(snapshot_status=existing_status, computed_at=None)
            UsageSnapshot.objects.for_team(self.team.id).filter(id=existing.id).update(
                created_at=datetime(2026, 10, 26, 12, 0, tzinfo=UTC) - existing_age, error_message=existing_error
            )
        temporal = MagicMock()
        temporal.start_workflow = AsyncMock()

        with patch(_FLAG, return_value=True), patch(_TEMPORAL, return_value=temporal):
            response = self.client.post(f"/api/projects/{self.team.id}/data_catalog/usage/recompute/")

        assert response.status_code == expected_status, response.json()
        started = expected_status == status.HTTP_202_ACCEPTED
        assert temporal.start_workflow.await_count == (1 if started else 0)
        assert UsageSnapshot.objects.for_team(self.team.id).count() == (1 if existing_status else 0) + started
        if started:
            assert response.json()["status"] == UsageSnapshotStatus.COMPUTING
        if existing_status == UsageSnapshotStatus.COMPUTING and started:
            dead = UsageSnapshot.objects.for_team(self.team.id).get(id=existing.id)
            assert dead.status == UsageSnapshotStatus.ERROR

    @parameterized.expand(
        [
            ("workflow_never_started", RPCError("not found", RPCStatusCode.NOT_FOUND, b""), UsageSnapshotStatus.ERROR),
            ("workflow_started_but_reply_lost", None, UsageSnapshotStatus.COMPUTING),
        ]
    )
    def test_recompute_closes_the_row_only_when_no_workflow_started(
        self, _name: str, describe_error: RPCError | None, expected_row_status: UsageSnapshotStatus
    ) -> None:
        temporal = MagicMock()
        temporal.start_workflow = AsyncMock(side_effect=RuntimeError("connection reset by temporal-frontend:7233"))
        temporal.get_workflow_handle.return_value.describe = AsyncMock(side_effect=describe_error)
        self.client.raise_request_exception = False

        with patch(_FLAG, return_value=True), patch(_TEMPORAL, return_value=temporal):
            response = self.client.post(f"/api/projects/{self.team.id}/data_catalog/usage/recompute/")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        row = UsageSnapshot.objects.for_team(self.team.id).get()
        assert row.status == expected_row_status
        assert row.error_message == ("" if describe_error is None else SCAN_START_FAILED_MESSAGE)

    @parameterized.expand(
        [
            ("eligible", True, False, True, True, 1),
            ("deployment_cannot_scan", False, False, True, True, 0),
            ("only_deleted_metrics", True, True, True, True, 0),
            ("no_ai_consent", True, False, False, True, 0),
            ("flag_off", True, False, True, False, 0),
            ("flag_check_fails", True, False, True, RuntimeError("flag service unavailable"), 0),
        ]
    )
    def test_weekly_run_scans_each_eligible_team_once(
        self,
        _name: str,
        supported: bool,
        metrics_deleted: bool,
        ai_approved: bool,
        flag: bool | Exception,
        expected_count: int,
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save()
        upsert_metric(team=self.team, user=self.user, name="mrr", description="Monthly revenue")
        upsert_metric(team=self.team, user=self.user, name="arr", description="Annual revenue")
        Metric.objects.for_team(self.team.id).update(deleted=metrics_deleted)
        flag_result = {"side_effect": flag} if isinstance(flag, Exception) else {"return_value": flag}

        with (
            patch(f"{_SCAN}.usage_scans_supported", return_value=supported),
            patch(f"{_SCAN}.posthoganalytics.feature_enabled", **flag_result),
        ):
            due = teams_due_for_scan()

        assert due.count(self.team.id) == expected_count

    def test_a_retried_create_returns_the_row_its_first_attempt_made(self) -> None:
        snapshot_id = uuid4()
        first = create_usage_snapshot(self.team.id, snapshot_id=snapshot_id)
        second = create_usage_snapshot(self.team.id, snapshot_id=snapshot_id)

        assert first.id == second.id == snapshot_id
        assert UsageSnapshot.objects.for_team(self.team.id).count() == 1
