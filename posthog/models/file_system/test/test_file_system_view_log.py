import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.test import TestCase, override_settings

from posthog.models import FileSystem, FileSystemViewLog, Organization, Team, User
from posthog.models.ai_events.test_util import bulk_create_ai_events
from posthog.models.file_system.agent_history import AgentFileAccess, get_agent_history, refresh_agent_history
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.file_system.file_system_view_log import (
    ViewDayRow,
    _merge_view_day_rows,
    get_recent_file_system_items,
    log_file_system_view,
)
from posthog.tasks.file_system import refresh_agent_history_task

from products.dashboards.backend.models.dashboard import Dashboard
from products.product_analytics.backend.facade.models import Insight


@override_settings(
    CLOUD_DEPLOYMENT="US", CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class TestAgentHistory(ClickhouseTestMixin, BaseTest):
    def test_existing_traces_keep_user_project_region_and_dates_scoped(self) -> None:
        self.team.timezone = "Asia/Kathmandu"
        self.team.save()
        moment = datetime(2026, 11, 15, 12, tzinfo=UTC)
        child = Team.objects.create(organization=self.organization, name="Child", parent_team=self.team)
        analytics_team = Team.objects.create(organization=self.organization, name="Analytics")
        assert self.user.distinct_id is not None
        defaults = {
            "$mcp_project_id": self.team.id,
            "$mcp_project_uuid": str(self.team.uuid),
            "$mcp_region": "us",
            "$ai_is_error": False,
            "$ai_span_name": "feature-flag-get-definition",
            "$ai_input_state": json.dumps({"id": 100}),
        }
        cases: list[tuple[dict[str, Any], datetime, str | None]] = [
            ({}, moment, self.user.distinct_id),
            ({}, moment - timedelta(hours=1), self.user.distinct_id),
            ({}, moment - timedelta(hours=18, minutes=20), self.user.distinct_id),
            (
                {
                    "$ai_span_name": "create-feature-flag",
                    "$ai_input_state": "{}",
                    "$ai_output_state": "id: 101\nkey: example-flag",
                },
                moment - timedelta(hours=17, minutes=40),
                self.user.distinct_id,
            ),
            (
                {
                    "$ai_span_name": "feature-flag-get-definition-by-key",
                    "$ai_input_state": "{}",
                    "$ai_output_state": json.dumps(
                        {"content": [{"type": "text", "text": "id: 102\nkey: another-flag"}]}
                    ),
                },
                moment,
                self.user.distinct_id,
            ),
            (
                {
                    "$ai_span_name": "dashboard-create",
                    "$ai_input_state": "{}",
                    "$ai_output_state": '<dashboard-reference informational="true">\n{"id":103}\n</dashboard-reference>',
                },
                moment,
                self.user.distinct_id,
            ),
            ({"$mcp_project_id": child.id, "$ai_input_state": '{"id":501}'}, moment, self.user.distinct_id),
            ({"$mcp_project_uuid": str(uuid4()), "$ai_input_state": '{"id":502}'}, moment, self.user.distinct_id),
            ({"$mcp_region": "eu", "$ai_input_state": '{"id":503}'}, moment, self.user.distinct_id),
            ({"$ai_is_error": True, "$ai_input_state": '{"id":504}'}, moment, self.user.distinct_id),
            ({"is_impersonated": True, "$ai_input_state": '{"id":505}'}, moment, self.user.distinct_id),
            ({"suppress_analytics": True, "$ai_input_state": '{"id":506}'}, moment, self.user.distinct_id),
            (
                {"$mcp_project_id": child.id, "$mcp_project_uuid": str(child.uuid), "$ai_input_state": '{"id":104}'},
                moment,
                self.user.distinct_id,
            ),
            ({"$ai_input_state": '{"id":507}'}, moment, "another-user"),
            ({"$ai_input_state": '{"id":508}'}, moment - timedelta(days=36), self.user.distinct_id),
            (
                {
                    "$ai_span_name": "feature-flag-get-all",
                    "$ai_input_state": '{"id":509}',
                    "$ai_output_state": '{"id":510}',
                },
                moment,
                self.user.distinct_id,
            ),
            ({"$ai_input_state": "{}", "$ai_output_state": "found: false\nkey: absent"}, moment, self.user.distinct_id),
            ({"$ai_input_state": json.dumps({"id": "x" * 201})}, moment, self.user.distinct_id),
        ]
        payloads = []
        for properties, timestamp, distinct_id in cases:
            payload = {
                "team": analytics_team,
                "event": "$ai_span",
                "distinct_id": distinct_id,
                "timestamp": timestamp,
                "event_uuid": str(uuid4()),
                "properties": {**defaults, **properties, "$ai_trace_id": str(uuid4())},
            }
            payloads.append(payload)
            _create_event(**payload)
        bulk_create_ai_events(payloads)
        flush_persons_and_events()
        with (
            override_settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=analytics_team.id),
            time_machine.travel(moment, tick=False),
        ):
            refresh_agent_history_task.apply(args=(self.team.id, self.user.id), throw=True)
            history = get_agent_history(self.team, self.user)
        self.assertEqual(
            {(access.type, access.ref) for access in history.accesses},
            {
                ("feature_flag", "100"),
                ("feature_flag", "101"),
                ("feature_flag", "102"),
                ("dashboard", "103"),
                ("feature_flag", "104"),
            },
        )
        access = next(access for access in history.accesses if access.ref == "100")
        self.assertEqual(access.view_days, (date(2026, 11, 14), date(2026, 11, 15)))
        self.assertEqual(
            next(access for access in history.accesses if access.ref == "101").view_days, (date(2026, 11, 15),)
        )
        with (
            time_machine.travel(moment, tick=False),
            patch("posthog.hogql.query.execute_hogql_query", side_effect=AssertionError("Cache hit must not query")),
        ):
            self.assertEqual(get_agent_history(self.team, self.user), history)
        with (
            time_machine.travel(moment + timedelta(minutes=10), tick=False),
            patch("posthog.tasks.file_system.refresh_agent_history_task.delay") as enqueue,
        ):
            self.assertEqual(get_agent_history(self.team, self.user), history)
            self.assertEqual(get_agent_history(self.team, self.user), history)
            self.assertEqual(enqueue.call_count, 1)
            with (
                override_settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=analytics_team.id),
                patch("posthog.hogql.query.execute_hogql_query", side_effect=RuntimeError("Source unavailable")),
            ):
                self.assertEqual(refresh_agent_history(self.team, self.user), history)

    def test_cold_cache_schedules_once_and_keeps_users_separate(self) -> None:
        with patch("posthog.tasks.file_system.refresh_agent_history_task.delay") as enqueue:
            self.assertEqual(get_agent_history(self.team, self.user).accesses, ())
            self.assertEqual(get_agent_history(self.team, self.user).accesses, ())
            self.assertEqual(enqueue.call_count, 1)
            other_user = User.objects.create_user("another@example.com", "password", "Another")
            self.assertEqual(get_agent_history(self.team, other_user).accesses, ())
            self.assertEqual(enqueue.call_count, 2)
        with (
            override_settings(CLOUD_DEPLOYMENT="EU"),
            patch(
                "posthog.tasks.file_system.refresh_agent_history_task.delay", side_effect=AssertionError("Wrong region")
            ),
        ):
            self.assertEqual(get_agent_history(self.team, self.user).accesses, ())


class FileSystemWithLastViewed(Protocol):
    ref: str
    last_viewed_at: datetime | None


class TestFileSystemViewLog(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_user("user@posthog.com", "password", "User")

    def test_agent_merge_streams_browser_history(self) -> None:
        moment = datetime(2026, 11, 15, 12, tzinfo=UTC)
        today = moment.date()

        def browser() -> Iterator[ViewDayRow]:
            yield "dashboard", "shared", moment - timedelta(hours=1), [today - timedelta(days=1)]
            raise AssertionError("The remaining browser history must stay unread until the next result")

        rows = _merge_view_day_rows(browser(), [("dashboard", "shared", moment, [today])])
        row_type, ref, viewed_at, days = next(rows)
        self.assertEqual((row_type, ref, viewed_at), ("dashboard", "shared", moment))
        self.assertEqual(set(days or []), {today - timedelta(days=1), today})

    def test_cached_agent_accesses_merge_with_browser_days_after_access_filtering(self) -> None:
        moment = datetime(2026, 11, 15, 12, tzinfo=UTC)
        today = moment.date()
        for ref in ("browser", "shared", "agent", "denied"):
            FileSystem.objects.create(team=self.team, type="dashboard", ref=ref, path=ref)
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="dashboard",
            ref="shared",
            viewed_at=moment - timedelta(hours=2),
            view_days=[today - timedelta(days=1), today],
        )
        FileSystemViewLog.objects.create(
            team=self.team,
            user=self.user,
            type="dashboard",
            ref="browser",
            viewed_at=moment - timedelta(hours=3),
            view_days=[today - timedelta(days=3), today],
        )
        accesses = [
            AgentFileAccess(type="dashboard", ref=ref, viewed_at=moment + timedelta(hours=offset), view_days=days)
            for ref, offset, days in (
                ("shared", 0, (today - timedelta(days=1), today)),
                ("agent", 1, (today - timedelta(days=2), today - timedelta(days=1), today)),
                ("denied", 2, tuple(today - timedelta(days=day) for day in range(10))),
                ("deleted", 3, (today - timedelta(days=1), today)),
            )
        ]
        permitted = FileSystem.objects.filter(team=self.team).exclude(ref="denied")
        for descending, limit, expected in (
            (True, 2, ["agent", "shared"]),
            (False, 2, ["browser", "shared"]),
            (True, None, ["agent", "shared", "browser"]),
            (True, 0, []),
        ):
            with self.subTest(descending=descending, limit=limit):
                items = get_recent_file_system_items(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    agent_accesses=accesses,
                    file_system_queryset=permitted,
                    descending=descending,
                    limit=limit,
                )
                self.assertEqual([item.ref for item in items], expected)
        with time_machine.travel(moment, tick=False), self.assertNumQueries(3):
            frequent = get_recent_file_system_items(
                team_id=self.team.id,
                user_id=self.user.id,
                agent_accesses=accesses,
                file_system_queryset=permitted,
                frequent_on=today,
                limit=2,
            )
        self.assertEqual([item.ref for item in frequent], ["agent", "shared"])
        self.assertEqual(
            FileSystemViewLog.objects.get(team=self.team, ref="shared").view_days, [today - timedelta(days=1), today]
        )

    def test_recent_items_sorting_by_views(self) -> None:
        insight = Insight.objects.create(
            team=self.team,
            name="Insight",
            saved=True,
            created_by=self.user,
            last_modified_by=self.user,
        )
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard", created_by=self.user)

        with time_machine.travel("2024-01-01T10:00:00Z", tick=False):
            log_file_system_view(user=self.user, obj=insight)

        with time_machine.travel("2024-01-02T10:00:00Z", tick=False):
            log_file_system_view(user=self.user, obj=dashboard)

        with time_machine.travel("2024-01-03T10:00:00Z", tick=False):
            log_file_system_view(user=self.user, obj=dashboard)

        view_order = [
            cast(FileSystemWithLastViewed, item)
            for item in get_recent_file_system_items(team_id=self.team.id, user_id=self.user.id)
        ]

        self.assertGreaterEqual(len(view_order), 2)
        self.assertEqual([item.ref for item in view_order[:2]], [str(dashboard.id), insight.short_id])
        self.assertEqual(
            view_order[0].last_viewed_at,
            datetime(2024, 1, 3, 10, 0, 0, tzinfo=UTC),
        )

        dashboard_logs = FileSystemViewLog.objects.filter(
            team=self.team, user=self.user, type="dashboard", ref=str(dashboard.id)
        )
        self.assertEqual(dashboard_logs.count(), 1)
        self.assertEqual(
            dashboard_logs.first().viewed_at if dashboard_logs.first() else None,  # type: ignore
            datetime(2024, 1, 3, 10, 0, 0, tzinfo=UTC),
        )

        insight_logs = FileSystemViewLog.objects.filter(
            team=self.team, user=self.user, type="insight", ref=insight.short_id
        )
        self.assertEqual(insight_logs.count(), 1)
        insight_first_log = insight_logs.first()
        self.assertIsNotNone(insight_first_log)
        if insight_first_log is not None:
            self.assertEqual(
                insight_first_log.viewed_at,
                datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC),
            )

        file_system_refs = FileSystem.objects.filter(team=self.team).values_list("type", "ref")
        self.assertIn(("insight", insight.short_id), file_system_refs)
        self.assertIn(("dashboard", str(dashboard.id)), file_system_refs)

    def test_log_updates_are_rate_limited(self) -> None:
        insight = Insight.objects.create(
            team=self.team,
            name="Insight",
            saved=True,
            created_by=self.user,
            last_modified_by=self.user,
        )

        with time_machine.travel("2024-02-01T10:00:00Z", tick=False):
            log_file_system_view(user=self.user, obj=insight)

        with time_machine.travel("2024-02-01T10:00:03Z", tick=False):
            log_file_system_view(user=self.user, obj=insight)

        with time_machine.travel("2024-02-01T10:00:10Z", tick=False):
            log_file_system_view(user=self.user, obj=insight)

        logs = FileSystemViewLog.objects.filter(team=self.team, user=self.user, type="insight", ref=insight.short_id)
        self.assertEqual(logs.count(), 1)
        self.assertEqual(
            logs.first().viewed_at if logs.first() else None,  # type: ignore
            datetime(2024, 2, 1, 10, 0, 10, tzinfo=UTC),
        )

    def test_view_log_keeps_one_entry_per_project_day_for_the_last_five_weeks(self) -> None:
        self.team.timezone = "America/Los_Angeles"
        self.team.save()
        for moment in ("2024-02-01T09:00:00Z", "2024-02-01T17:00:00Z", "2024-02-20T09:00:00Z", "2024-03-11T03:00:00Z"):
            with time_machine.travel(moment, tick=False):
                log_file_system_view(user=self.user, obj=self._representation(), team_id=self.team.id)

        log = FileSystemViewLog.objects.get(team=self.team, user=self.user, type="doc", ref="ref-1")
        self.assertEqual(log.view_days, [date(2024, 2, 20), date(2024, 3, 10)])

    def _representation(self, *, surface: str = "web", ref: str = "ref-1") -> FileSystemRepresentation:
        return FileSystemRepresentation(base_folder="", type="doc", ref=ref, name="", href="", meta={}, surface=surface)

    def test_view_log_stores_surface_from_representation(self) -> None:
        log_file_system_view(user=self.user, obj=self._representation(surface="desktop"), team_id=self.team.id)

        log = FileSystemViewLog.objects.get(team=self.team, user=self.user, type="doc", ref="ref-1")
        self.assertEqual(log.surface, "desktop")

    def test_view_log_defaults_to_web_surface(self) -> None:
        log_file_system_view(user=self.user, obj=self._representation(surface="web"), team_id=self.team.id)

        log = FileSystemViewLog.objects.get(team=self.team, user=self.user, type="doc", ref="ref-1")
        self.assertEqual(log.surface, "web")

    def test_view_log_refreshes_surface_on_review_from_another_surface(self) -> None:
        # The same (type, ref) can exist in two surfaces; the single view-log row must follow the
        # most recent view's surface rather than keep the surface it was first logged under.
        log_file_system_view(user=self.user, obj=self._representation(surface="web"), team_id=self.team.id)
        log_file_system_view(user=self.user, obj=self._representation(surface="desktop"), team_id=self.team.id)

        logs = FileSystemViewLog.objects.filter(team=self.team, user=self.user, type="doc", ref="ref-1")
        self.assertEqual(logs.count(), 1)
        self.assertEqual(logs.first().surface, "desktop")  # type: ignore

    def test_delete_signal_only_drops_view_logs_for_the_deleted_surface(self) -> None:
        # The (team, user, type, ref) unique constraint allows only one view log per item, so the
        # surviving surface holds the single row. Deleting the other surface's file must scope its
        # cleanup by surface and leave this row intact.
        web_file = FileSystem.objects.create(team=self.team, path="Web", type="doc", ref="R", surface="web")
        FileSystem.objects.create(team=self.team, path="Desktop", type="doc", ref="R", surface="desktop")
        web_log = FileSystemViewLog.objects.create(team=self.team, user=self.user, type="doc", ref="R", surface="web")

        FileSystem.objects.get(path="Desktop").delete()

        self.assertTrue(FileSystemViewLog.objects.filter(pk=web_log.pk).exists())
        self.assertTrue(FileSystem.objects.filter(pk=web_file.pk).exists())
