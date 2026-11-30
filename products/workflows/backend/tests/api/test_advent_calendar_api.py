import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.cache import caches
from django.db import connections, transaction
from django.db.models.signals import post_save, pre_delete
from django.test import TransactionTestCase, override_settings

from django_redis.cache import RedisCache
from parameterized import parameterized
from rest_framework import status

from posthog.models import Organization, Team, User
from posthog.models.instance_setting import override_instance_config
from posthog.rate_limit import is_rate_limit_enabled
from posthog.test.lagging_redis_reader import lagging_reader_caches, unique_key_prefix
from posthog.test.waiting import wait_until

from products.workflows.backend.facade.advent_calendar import answer_advent_calendar, open_advent_calendar_door
from products.workflows.backend.facade.enums import AdventCalendarDay, AdventCalendarOption
from products.workflows.backend.models import AdventCalendarAnswer, AdventCalendarDoorOpen


class TestAdventCalendarAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.outsider = User.objects.create_and_join(self.organization, "outsider@example.com", "password")
        flag_patch = patch(
            "posthog.permissions.posthog_feature_flag_enabled",
            side_effect=lambda flag, distinct_id, **kwargs: (
                flag == "workflows-advent-calendar" and distinct_id != str(self.outsider.distinct_id)
            ),
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)

    def _url(self, team: Team, action: str) -> str:
        return f"/api/projects/{team.id}/workflow_advent_calendar/{action}/"

    def _answer_as(self, user: User, team: Team, day: int, option: str) -> Any:
        self.client.force_login(user)
        response = self.client.post(self._url(team, "answer"), {"day": day, "option": option})
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _open_door_as(self, user: User, day: int, hoggy: str, utc_offset_minutes: int) -> Any:
        self.client.force_login(user)
        response = self.client.post(
            self._url(self.team, "open"), {"day": day, "hoggy": hoggy, "utc_offset_minutes": utc_offset_minutes}
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _results(self) -> list[dict[str, Any]]:
        self.client.force_login(self.user)
        response = self.client.get(self._url(self.team, "results"))
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["questions"]

    def _member_of_another_organization(self, email: str) -> tuple[User, Team]:
        organization = Organization.objects.create(name="Other organization")
        team = Team.objects.create(organization=organization, name="Other project")
        user = User.objects.create_and_join(organization, email, "password")
        return user, team

    def test_results_count_answers_from_every_project_and_show_only_the_callers_own_answers(self) -> None:
        james_fan, other_team = self._member_of_another_organization("james-fan@example.com")
        self._answer_as(james_fan, other_team, 2, "james")
        self._answer_as(james_fan, other_team, 5, "yes")
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", "password")
        self._answer_as(teammate, self.team, 2, "tim")
        self._answer_as(self.user, self.team, 2, "tim")

        questions = self._results()

        assert [question["day"] for question in questions] == [2, 5, 10, 13, 18, 21]
        results = {question["day"]: question for question in questions}
        assert results[2] == {
            "day": 2,
            "answer": "tim",
            "shares": [{"option": "james", "share": 33}, {"option": "tim", "share": 67}],
        }
        assert results[5] == {
            "day": 5,
            "answer": None,
            "shares": [{"option": "yes", "share": 100}, {"option": "no", "share": 0}],
        }
        assert results[21] == {
            "day": 21,
            "answer": None,
            "shares": [{"option": "coffee", "share": 0}, {"option": "tea", "share": 0}],
        }

    def test_answers_and_door_opens_of_deleted_accounts_are_removed(self) -> None:
        leaver = User.objects.create_and_join(self.organization, "leaver@example.com", "password")
        self._answer_as(leaver, self.team, 18, "no")
        self._open_door_as(leaver, 18, "hoggy-santa", 60)
        self._answer_as(self.user, self.team, 18, "yes")
        self._open_door_as(self.user, 18, "hoggy-elf", 0)
        leaver.organization_memberships.all().delete()
        self.client.force_login(leaver)

        def vote_lands_during_the_deletion(sender: type, instance: User, **kwargs: Any) -> None:
            AdventCalendarAnswer.objects.create(user_id=instance.id, day=21, option="tea")

        pre_delete.connect(vote_lands_during_the_deletion, sender=User, dispatch_uid="advent_test_vote_during_deletion")
        self.addCleanup(pre_delete.disconnect, sender=User, dispatch_uid="advent_test_vote_during_deletion")

        deletion = self.client.delete("/api/users/@me/")

        assert deletion.status_code == status.HTTP_204_NO_CONTENT
        assert not AdventCalendarAnswer.objects.filter(user_id=leaver.id).exists()
        assert not AdventCalendarDoorOpen.objects.filter(user_id=leaver.id).exists()
        assert list(AdventCalendarDoorOpen.objects.values_list("user_id", "day", "hoggy")) == [
            (self.user.id, 18, "hoggy-elf")
        ]
        day_18 = next(question for question in self._results() if question["day"] == 18)
        assert day_18["shares"] == [{"option": "yes", "share": 100}, {"option": "no", "share": 0}]

    def test_the_first_answer_for_a_day_stands(self) -> None:
        self._answer_as(self.user, self.team, 13, "dark")

        second = self._answer_as(self.user, self.team, 13, "light")

        day_13 = next(question for question in second["questions"] if question["day"] == 13)
        assert day_13 == {
            "day": 13,
            "answer": "dark",
            "shares": [{"option": "dark", "share": 100}, {"option": "light", "share": 0}],
        }

    def test_the_first_open_of_a_door_stores_the_server_time_and_a_repeat_keeps_it(self) -> None:
        with time_machine.travel(datetime(2026, 12, 3, 7, 30, tzinfo=UTC), tick=False) as traveller:
            first = self._open_door_as(self.user, 3, "hoggy-santa", -300)
            traveller.shift(86400)
            repeat = self._open_door_as(self.user, 3, "hoggy-elf", 60)
            other_day = self._open_door_as(self.user, 4, "hoggy-elf", 60)

        assert first == {"day": 3, "opened_at": "2026-12-03T07:30:00Z", "ticket_days": [3], "ticket_earned": True}
        assert repeat == {**first, "ticket_earned": False}
        assert other_day == {
            "day": 4,
            "opened_at": "2026-12-04T07:30:00Z",
            "ticket_days": [3, 4],
            "ticket_earned": True,
        }
        stored = AdventCalendarDoorOpen.objects.get(user_id=self.user.id, day=3)
        assert (stored.hoggy, stored.utc_offset_minutes) == ("hoggy-santa", -300)

    @parameterized.expand(
        [
            ("on_its_day", "2026-12-03T07:30:00", 0, [3]),
            ("a_day_late", "2026-12-04T07:30:00", 0, []),
            ("a_year_early", "2025-12-03T07:30:00", 0, []),
            ("west_bound_still_the_day_before", "2026-12-03T11:59:00", -720, []),
            ("west_bound_on_its_day", "2026-12-03T12:00:00", -720, [3]),
            ("east_bound_on_its_day", "2026-12-02T10:00:00", 840, [3]),
            ("east_bound_already_the_day_after", "2026-12-03T10:00:00", 840, []),
        ]
    )
    def test_a_ticket_counts_a_first_open_on_its_day_in_the_stored_offset(
        self, _name: str, opened_at: str, utc_offset_minutes: int, ticket_days: list[int]
    ) -> None:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", "password")
        with time_machine.travel(datetime(2026, 12, 3, 7, 30, tzinfo=UTC), tick=False):
            self._open_door_as(teammate, 3, "hoggy-santa", 0)
        with time_machine.travel(datetime.fromisoformat(opened_at).replace(tzinfo=UTC), tick=False):
            opened = self._open_door_as(self.user, 3, "hoggy-santa", utc_offset_minutes)
        self.client.force_login(self.user)
        results = self.client.get(self._url(self.team, "results")).json()
        answered = self._answer_as(self.user, self.team, 2, "tim")

        assert [opened["ticket_days"], results["ticket_days"], answered["ticket_days"]] == [ticket_days] * 3
        assert opened["ticket_earned"] == (ticket_days == [3])

    def test_an_open_as_another_person_than_the_signed_in_one_stores_nothing(self) -> None:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", "password")
        self.client.force_login(self.user)
        url = self._url(self.team, "open")
        body = {"hoggy": "hoggy-santa", "utc_offset_minutes": 0}

        as_teammate = self.client.post(url, {**body, "day": 2, "user_uuid": str(teammate.uuid)}, format="json")
        as_self = self.client.post(url, {**body, "day": 3, "user_uuid": str(self.user.uuid)}, format="json")

        assert (as_teammate.status_code, as_self.status_code) == (status.HTTP_409_CONFLICT, status.HTTP_200_OK)
        assert list(AdventCalendarDoorOpen.objects.values_list("user_id", "day")) == [(self.user.id, 3)]

    @parameterized.expand(
        [
            ("day_before_the_first", {"day": 0, "hoggy": "hoggy-santa", "utc_offset_minutes": 0}),
            ("day_after_the_last", {"day": 25, "hoggy": "hoggy-santa", "utc_offset_minutes": 0}),
            ("uppercase_hoggy", {"day": 1, "hoggy": "Hoggy", "utc_offset_minutes": 0}),
            ("hoggy_with_a_path", {"day": 1, "hoggy": "../hoggy", "utc_offset_minutes": 0}),
            ("hoggy_too_long", {"day": 1, "hoggy": "h" * 65, "utc_offset_minutes": 0}),
            ("offset_west_of_utc_minus_12", {"day": 1, "hoggy": "hoggy-santa", "utc_offset_minutes": -721}),
            ("offset_east_of_utc_plus_14", {"day": 1, "hoggy": "hoggy-santa", "utc_offset_minutes": 841}),
            ("missing_offset", {"day": 1, "hoggy": "hoggy-santa"}),
            ("hoggy_sent_as_a_number", {"day": 1, "hoggy": 123, "utc_offset_minutes": 0}),
            ("hoggy_padded_with_spaces", {"day": 1, "hoggy": " hoggy-santa", "utc_offset_minutes": 0}),
            ("hoggy_ending_in_a_newline", {"day": 1, "hoggy": "hoggy-santa\n", "utc_offset_minutes": 0}),
        ]
    )
    def test_open_rejects_a_door_hoggy_or_offset_out_of_range(self, _name: str, body: dict[str, Any]) -> None:
        response = self.client.post(self._url(self.team, "open"), body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not AdventCalendarDoorOpen.objects.exists()

    @parameterized.expand(
        [
            ("day_without_a_question", {"day": 3, "option": "yes"}),
            ("option_of_another_day", {"day": 2, "option": "yes"}),
            ("free_text_option", {"day": 10, "option": "both"}),
            ("missing_option", {"day": 10}),
        ]
    )
    def test_answer_rejects_anything_outside_the_six_questions(self, _name: str, body: dict[str, Any]) -> None:
        response = self.client.post(self._url(self.team, "answer"), body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not AdventCalendarAnswer.objects.exists()

    def test_people_outside_the_advent_calendar_rollout_can_neither_answer_open_nor_read(self) -> None:
        self.client.force_login(self.outsider)

        answer = self.client.post(self._url(self.team, "answer"), {"day": 2, "option": "tim"})
        results = self.client.get(self._url(self.team, "results"))
        door = self.client.post(
            self._url(self.team, "open"), {"day": 2, "hoggy": "hoggy-santa", "utc_offset_minutes": 0}
        )

        assert answer.status_code == status.HTTP_403_FORBIDDEN
        assert results.status_code == status.HTTP_403_FORBIDDEN
        assert door.status_code == status.HTTP_403_FORBIDDEN
        assert not AdventCalendarAnswer.objects.exists()
        assert not AdventCalendarDoorOpen.objects.exists()
        self._results()

    def test_each_signed_in_person_has_their_own_request_budget_and_a_separate_one_for_door_opens(self) -> None:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", "password")
        with (
            override_settings(
                CACHES={**settings.CACHES, **lagging_reader_caches(unique_key_prefix("test-advent-calendar-throttle"))}
            ),
            override_instance_config("RATE_LIMIT_ENABLED", False),
        ):
            try:
                is_rate_limit_enabled.cache_clear()
                self._answer_as(self.user, self.team, 2, "tim")
                for _ in range(29):
                    self._results()
                over_budget = self.client.get(self._url(self.team, "results"))
                opens_over_budget = [
                    self.client.post(
                        self._url(self.team, "open"), {"day": 24, "hoggy": "hoggy-santa", "utc_offset_minutes": 0}
                    ).status_code
                    for _ in range(61)
                ]
                teammate_answer = self._answer_as(teammate, self.team, 2, "james")
            finally:
                for alias in ("default", "throttle_history"):
                    redis_cache = caches[alias]
                    assert isinstance(redis_cache, RedisCache)
                    redis_cache.delete_pattern("*")
                is_rate_limit_enabled.cache_clear()

        assert over_budget.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert opens_over_budget == [status.HTTP_200_OK] * 60 + [status.HTTP_429_TOO_MANY_REQUESTS]
        assert teammate_answer["questions"][0]["shares"] == [
            {"option": "james", "share": 50},
            {"option": "tim", "share": 50},
        ]


class TestAdventCalendarAnswers(BaseTest):
    def test_an_answer_for_an_account_deleted_meanwhile_stores_nothing(self) -> None:
        answer_advent_calendar(self.user.id + 1000, AdventCalendarDay.COFFEE_OR_TEA, AdventCalendarOption.TEA)

        assert not AdventCalendarAnswer.objects.exists()

    def test_a_door_opened_by_an_account_deleted_meanwhile_stores_nothing(self) -> None:
        assert open_advent_calendar_door(self.user.id + 1000, 7, "hoggy-santa", 0) is None
        assert not AdventCalendarDoorOpen.objects.exists()


class TestAdventCalendarDoorOpenRace(TransactionTestCase):
    def _run_while_the_account_deletion_is_uncommitted(self, account: User, action: Callable[[], Any]) -> list[Any]:
        finished = threading.Event()
        runner_pids: list[int] = []
        results: list[Any] = []

        def run() -> None:
            try:
                connections["default"].ensure_connection()
                runner_pids.append(connections["default"].connection.info.backend_pid)
                results.append(action())
            finally:
                finished.set()
                connections.close_all()

        def runner_waits_on_the_deletion() -> bool:
            if not runner_pids:
                return False
            with connections["default"].cursor() as cursor:
                cursor.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                    [runner_pids[0]],
                )
                row = cursor.fetchone()
            return row is not None and bool(row[0])

        runner = threading.Thread(target=run)
        try:
            with transaction.atomic():
                account.delete()
                runner.start()
                wait_until(lambda: finished.is_set() or runner_waits_on_the_deletion())
        finally:
            if runner.ident is not None:
                runner.join(timeout=10)
        assert not runner.is_alive()
        return results

    def test_a_door_opened_while_its_account_is_being_deleted_is_not_left_behind(self) -> None:
        racer = User.objects.create_user(email="racer@example.com", password=None, first_name="Racer")
        racer_id = racer.id

        results = self._run_while_the_account_deletion_is_uncommitted(
            racer,
            lambda: open_advent_calendar_door(user_id=racer_id, day=5, hoggy="hoggy-santa", utc_offset_minutes=0),
        )

        assert results == [None]
        assert not AdventCalendarDoorOpen.objects.exists()

    def test_an_open_from_an_account_deleted_after_sign_in_returns_not_found(self) -> None:
        organization = Organization.objects.create(name="Racers")
        team = Team.objects.create(organization=organization, name="Racers project")
        racer = User.objects.create_and_join(organization, "racer@example.com", "password")
        flag_patch = patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True)
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        self.client.force_login(racer)

        results = self._run_while_the_account_deletion_is_uncommitted(
            racer,
            lambda: self.client.post(
                f"/api/projects/{team.id}/workflow_advent_calendar/open/",
                {"day": 2, "hoggy": "hoggy-santa", "utc_offset_minutes": 0},
                content_type="application/json",
            ),
        )

        assert [response.status_code for response in results] == [status.HTTP_404_NOT_FOUND]
        assert not AdventCalendarDoorOpen.objects.exists()

    def test_an_open_whose_account_is_deleted_right_after_it_commits_reports_no_ticket(self) -> None:
        racer = User.objects.create_user(email="racer@example.com", password=None, first_name="Racer")

        def delete_the_account_once_the_open_commits(
            sender: type, instance: AdventCalendarDoorOpen, **kwargs: Any
        ) -> None:
            transaction.on_commit(lambda: User.objects.get(pk=instance.user_id).delete())

        post_save.connect(
            delete_the_account_once_the_open_commits,
            sender=AdventCalendarDoorOpen,
            dispatch_uid="advent_test_delete_after_open",
        )
        self.addCleanup(
            post_save.disconnect, sender=AdventCalendarDoorOpen, dispatch_uid="advent_test_delete_after_open"
        )

        with time_machine.travel(datetime(2026, 12, 5, 9, 0, tzinfo=UTC), tick=False):
            result = open_advent_calendar_door(user_id=racer.id, day=5, hoggy="hoggy-santa", utc_offset_minutes=0)

        assert result is not None
        assert (result.ticket_earned, result.ticket_days) == (False, ())
