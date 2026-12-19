from datetime import timedelta
from uuid import uuid4

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, OrganizationMembership, Team, User

from products.notifications.backend.facade.testing import stored_notifications_for_team
from products.tasks.backend.models import Task, TaskPresence, TaskRun
from products.tasks.backend.push_dispatcher import (
    notify_task_run_awaiting_input,
    notify_task_run_cancelled,
    notify_task_run_completed,
    notify_task_run_failed,
    notify_task_run_turn_completed,
)
from products.tasks.backend.redis import get_tasks_cache

ENABLED_FLAGS = {"real-time-notifications", "posthog-ai-attention-notifications"}


class TestPostHogAINotifications(TestCase):
    def setUp(self) -> None:
        get_tasks_cache().clear()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = self._member("starter@example.com")
        self.task = Task.objects.create(
            team=self.team,
            title="Private chat title",
            description="what the user typed",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        self.task_run = TaskRun.objects.create(task=self.task, team=self.team, state={"mode": "interactive"})

        self.enabled_flags = set(ENABLED_FLAGS)
        flag_patcher = patch(
            "posthoganalytics.feature_enabled", side_effect=lambda flag, *_a, **_k: flag in self.enabled_flags
        )
        flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        capture_patcher = patch("products.tasks.backend.posthog_ai_notifications.posthoganalytics.capture")
        self.mock_capture = capture_patcher.start()
        self.addCleanup(capture_patcher.stop)

    def _member(self, email: str) -> User:
        user = User.objects.create_user(email=email, first_name="U", password="password")
        OrganizationMembership.objects.create(user=user, organization=self.organization)
        return user

    def _present(self, user: User, *, expires_in: timedelta) -> None:
        TaskPresence(
            team=self.team,
            task=self.task,
            user=user,
            device_id=str(uuid4()),
            expires_at=timezone.now() + expires_in,
        ).save()

    def _notify(self, notify_fn=notify_task_run_turn_completed) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            notify_fn(self.task_run)

    @parameterized.expand(
        [
            ("turn_completed", notify_task_run_turn_completed, "PostHog AI finished your chat"),
            ("awaiting", notify_task_run_awaiting_input, "PostHog AI needs your input"),
            ("failed", notify_task_run_failed, "PostHog AI ran into an error"),
        ]
    )
    def test_attention_kinds_notify_the_chat_starter(self, kind, notify_fn, body) -> None:
        self._notify(notify_fn)

        [notification] = stored_notifications_for_team(self.team.id)
        self.assertEqual(notification.notification_type, "posthog_ai_attention")
        self.assertEqual(notification.title, "PostHog")
        self.assertEqual(notification.body, body)
        self.assertEqual(notification.resource_id, str(self.task.id))
        self.assertEqual(notification.source_url, f"/project/{self.team.id}/ai?task={self.task.id}")
        self.assertEqual(notification.resolved_user_ids, [self.user.id])
        self.mock_capture.assert_called_once()
        self.assertEqual(self.mock_capture.call_args.kwargs["event"], "posthog_ai notification sent")
        self.assertEqual(self.mock_capture.call_args.kwargs["properties"]["kind"], kind)

    @parameterized.expand(
        [
            ("cancelled", "posthog_ai", "interactive", notify_task_run_cancelled),
            ("run_completed", "posthog_ai", "interactive", notify_task_run_completed),
            ("other_origin", "user_created", "interactive", notify_task_run_turn_completed),
            ("background_run", "posthog_ai", "background", notify_task_run_failed),
            ("flag_off", "posthog_ai", "interactive", notify_task_run_turn_completed),
        ]
    )
    def test_creates_nothing(self, case, origin, mode, notify_fn) -> None:
        self.task.origin_product = origin
        self.task.save(update_fields=["origin_product"])
        self.task_run.state = {"mode": mode}
        self.task_run.save(update_fields=["state"])
        if case == "flag_off":
            self.enabled_flags.discard("posthog-ai-attention-notifications")

        self._notify(notify_fn)

        self.assertEqual(stored_notifications_for_team(self.team.id), [])
        self.mock_capture.assert_not_called()

    def test_type_turned_off_in_preferences_creates_nothing(self) -> None:
        self.user.partial_notification_settings = {
            "realtime_notifications_disabled": {"posthog_ai_attention": {str(self.team.id): True}}
        }
        self.user.save(update_fields=["partial_notification_settings"])

        self._notify()

        self.assertEqual(stored_notifications_for_team(self.team.id), [])
        self.mock_capture.assert_not_called()

    @parameterized.expand([("live", timedelta(seconds=30), 0), ("expired", -timedelta(seconds=1), 1)])
    def test_presence_suppresses_only_while_live(self, _name, expires_in, expected_count) -> None:
        self._present(self.user, expires_in=expires_in)

        self._notify()

        self.assertEqual(len(stored_notifications_for_team(self.team.id)), expected_count)

    def test_one_recipient_watching_does_not_suppress_another(self) -> None:
        mobile_user = self._member("pickup@example.com")
        self.task.state = {"mobile_push_user_ids": [mobile_user.id]}
        self.task.save(update_fields=["state"])
        self._present(mobile_user, expires_in=timedelta(seconds=30))

        self._notify()

        self.assertEqual(
            [n.resolved_user_ids for n in stored_notifications_for_team(self.team.id)],
            [[self.user.id]],
        )

    def test_cooldown_collapses_duplicates(self) -> None:
        self._notify()
        self._notify()

        self.assertEqual(len(stored_notifications_for_team(self.team.id)), 1)
        self.mock_capture.assert_called_once()
