from datetime import UTC, date, datetime, timedelta
from typing import Protocol, cast

import time_machine

from django.test import TestCase

from posthog.models import FileSystem, FileSystemAgentViewLog, FileSystemViewLog, Organization, Team, User
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.file_system.file_system_view_log import (
    get_recent_file_system_items,
    log_agent_file_system_view,
    log_file_system_view,
)
from posthog.models.scoping import reset_current_team_id, set_current_team_id

from products.dashboards.backend.models.dashboard import Dashboard
from products.product_analytics.backend.facade.models import Insight


class FileSystemWithLastViewed(Protocol):
    ref: str
    last_viewed_at: datetime | None


class TestFileSystemViewLog(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_user("user@posthog.com", "password", "User")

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

    def test_agent_recents_merge_without_changing_browser_history(self) -> None:
        moment = datetime(2026, 11, 1, tzinfo=UTC)
        for ref in ("browser", "shared", "agent"):
            FileSystem.objects.create(team=self.team, type="dashboard", ref=ref, path=ref)
        for offset, ref in enumerate(("browser", "shared")):
            FileSystemViewLog.objects.create(
                team=self.team, user=self.user, type="dashboard", ref=ref, viewed_at=moment + timedelta(hours=offset)
            )
        for offset, ref in enumerate(("shared", "agent"), start=2):
            FileSystemAgentViewLog.objects.for_team(self.team.id).create(
                team=self.team, user=self.user, type="dashboard", ref=ref, viewed_at=moment + timedelta(hours=offset)
            )
        other_user = User.objects.create_user("other@example.com", None, "Other")
        FileSystemAgentViewLog.objects.for_team(self.team.id).create(
            team=self.team,
            user=other_user,
            type="dashboard",
            ref="browser",
            viewed_at=moment + timedelta(days=1),
        )

        browser = get_recent_file_system_items(team_id=self.team.id, user_id=self.user.id, limit=3)
        scope_token = set_current_team_id(self.team.id, resolved_from_team_id=self.team.id)
        self.addCleanup(reset_current_team_id, scope_token)
        with self.assertNumQueries(2):
            combined = get_recent_file_system_items(
                team_id=self.team.id, user_id=self.user.id, limit=3, include_agent=True
            )
        self.assertEqual([row.ref for row in browser], ["shared", "browser"])
        self.assertEqual([row.ref for row in combined], ["agent", "shared", "browser"])
        for descending, limit, expected in (
            (True, 2, ["agent", "shared"]),
            (True, None, ["agent", "shared", "browser"]),
            (False, 2, ["browser", "shared"]),
            (False, None, ["browser", "shared", "agent"]),
            (False, 0, []),
        ):
            with self.subTest(descending=descending, limit=limit):
                items = get_recent_file_system_items(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    limit=limit,
                    include_agent=True,
                    descending=descending,
                )
                self.assertEqual([row.ref for row in items], expected)
        self.assertEqual(
            FileSystemViewLog.objects.get(team=self.team, user=self.user, ref="shared").viewed_at,
            moment + timedelta(hours=1),
        )

    def test_agent_days_use_one_statement_and_keep_latest_access_on_late_updates(self) -> None:
        self.team.timezone = "America/Los_Angeles"
        self.team.save()
        moments = [
            datetime(2026, 2, 1, 9, tzinfo=UTC),
            datetime(2026, 2, 1, 17, tzinfo=UTC),
            datetime(2026, 2, 20, 9, tzinfo=UTC),
            datetime(2026, 3, 11, 3, tzinfo=UTC),
            datetime(2026, 3, 10, 6, tzinfo=UTC),
            datetime(2026, 1, 1, 9, tzinfo=UTC),
        ]
        for moment in moments:
            with self.assertNumQueries(1):
                log_agent_file_system_view(
                    user_id=self.user.id,
                    team_id=self.team.id,
                    file_type="doc",
                    ref="agent-doc",
                    surface="desktop" if moment == moments[-1] else "web",
                    viewed_at=moment,
                )

        row = FileSystemAgentViewLog.objects.for_team(self.team.id).get(user=self.user)
        self.assertEqual(row.view_days, [date(2026, 2, 20), date(2026, 3, 9), date(2026, 3, 10)])
        self.assertEqual(row.viewed_at, moments[3])
        self.assertEqual(row.surface, "web")
        self.assertFalse(FileSystemViewLog.objects.filter(team=self.team, user=self.user).exists())

        child = Team.objects.create(organization=self.organization, name="Child", parent_team=self.team)
        with self.assertNumQueries(1):
            log_agent_file_system_view(
                user_id=self.user.id,
                team_id=child.id,
                file_type="doc",
                ref="child-doc",
                surface="web",
                viewed_at=datetime(2026, 3, 10, 6, tzinfo=UTC),
            )
        child_row = FileSystemAgentViewLog.objects.for_team(self.team.id).get(ref="child-doc")
        self.assertEqual(child_row.team_id, self.team.id)
        self.assertEqual(child_row.view_days, [date(2026, 3, 9)])

    @time_machine.travel("2026-12-01T12:00:00Z", tick=False)
    def test_agent_frequency_merges_days_before_ranking_with_constant_queries(self) -> None:
        moment = datetime(2026, 12, 1, 12, tzinfo=UTC)
        today = moment.date()
        browser_days = {"browser": [1, 2, 3], "shared": [0, 1], "split": [0]}
        agent_days = {
            "agent": [0, 1, 2, 3],
            "shared": [0, 1],
            "split": [1],
            "burst": [0, 0, 0],
            "blocked": [0, 1, 2, 3, 4],
        }
        for ref in browser_days.keys() | agent_days.keys():
            FileSystem.objects.create(team=self.team, type="doc", ref=ref, path=ref)
        for model, cases in ((FileSystemViewLog, browser_days), (FileSystemAgentViewLog, agent_days)):
            logs = (
                FileSystemAgentViewLog.objects.for_team(self.team.id)
                if model is FileSystemAgentViewLog
                else FileSystemViewLog.objects.all()
            )
            for ref, days in cases.items():
                logs.create(
                    team=self.team,
                    user=self.user,
                    type="doc",
                    ref=ref,
                    surface="web",
                    viewed_at=moment - timedelta(days=min(days)),
                    view_days=[today - timedelta(days=day) for day in days],
                )
        for ref, surface, age in (("desktop", "desktop", 0), ("expired", "web", 40)):
            FileSystem.objects.create(team=self.team, type="doc", ref=ref, path=ref, surface=surface)
            FileSystemAgentViewLog.objects.for_team(self.team.id).create(
                team=self.team,
                user=self.user,
                type="doc",
                ref=ref,
                surface=surface,
                viewed_at=moment - timedelta(days=age),
                view_days=[today - timedelta(days=age + day) for day in range(6)],
            )
        other_user = User.objects.create_user("other@example.com", None, "Other")
        FileSystemAgentViewLog.objects.for_team(self.team.id).create(
            team=self.team,
            user=other_user,
            type="doc",
            ref="burst",
            surface="web",
            viewed_at=moment,
            view_days=[today - timedelta(days=day) for day in range(10)],
        )
        FileSystem.objects.bulk_create(
            [FileSystem(team=self.team, type="doc", ref=f"noise-{i}", path=f"Noise/{i}") for i in range(64)]
        )
        FileSystemAgentViewLog.objects.for_team(self.team.id).bulk_create(
            [
                FileSystemAgentViewLog(
                    team=self.team,
                    user=self.user,
                    type="doc",
                    ref=f"noise-{i}",
                    surface="web",
                    viewed_at=moment,
                    view_days=[today],
                )
                for i in range(64)
            ]
        )
        scope_token = set_current_team_id(self.team.id, resolved_from_team_id=self.team.id)
        self.addCleanup(reset_current_team_id, scope_token)
        for include_agent, expected in (
            (False, ["browser", "shared"]),
            (True, ["agent", "browser", "split", "shared"]),
        ):
            with self.assertNumQueries(2):
                items = get_recent_file_system_items(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    frequent_on=today,
                    include_agent=include_agent,
                    limit=4,
                    file_system_queryset=FileSystem.objects.filter(team=self.team).exclude(ref="blocked"),
                )
            self.assertEqual([item.ref for item in items], expected)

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
