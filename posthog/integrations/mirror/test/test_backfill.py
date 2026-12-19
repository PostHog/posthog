import csv
import math
import tempfile
from io import StringIO
from pathlib import Path
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import SimpleTestCase, override_settings

import requests
from parameterized import parameterized
from posthoganalytics import FeatureFlagResult
from prometheus_client import REGISTRY

from posthog.integrations import rollout
from posthog.integrations.backend.fake_backend import FakeBackend
from posthog.integrations.mirror import backfill as backfill_module
from posthog.integrations.mirror.backfill import Throttle, backfill
from posthog.integrations.mirror.tasks import mirror_integration_rows_batch
from posthog.integrations.test.credentials_service_stub import CredentialsServiceStub, write_signing_key
from posthog.models import Organization, Project, Team
from posthog.models.integration import Integration

URL = "http://credentials-service.test"
SECRET = "fake-secret-value-never-logged"
CIPHERTEXT = "gAAAAABfake-ciphertext-no-key-opens"
LOST_RACE = {"outcome": "conflict", "code": "concurrent_write"}


def _rows_metric(outcome: str, kind: str = "slack") -> float:
    return REGISTRY.get_sample_value("integrations_mirror_rows_total", {"kind": kind, "outcome": outcome}) or 0.0


def _retries_metric(reason: str) -> float:
    return REGISTRY.get_sample_value("integrations_mirror_task_retries_total", {"reason": reason}) or 0.0


def _give_ups(reason: str) -> float:
    labels = {"reason": reason, "kind": "slack", "operation": "backfill"}
    return REGISTRY.get_sample_value("integrations_mirror_task_give_ups_total", labels) or 0.0


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestThrottle(SimpleTestCase):
    @parameterized.expand(
        [
            ("first_batch_uses_one_second_of_burst", 50, [(0, 100)], [1.0]),
            ("time_already_spent_counts", 50, [(0, 100), (1, 100)], [1.0, 1.0]),
            ("back_to_back_waits_its_full_share", 50, [(0, 100), (0, 100)], [1.0, 2.0]),
            ("slow_enqueue_never_waits", 50, [(0, 10), (5, 10)], []),
            ("idle_time_saves_at_most_one_second", 50, [(0, 100), (1200, 100), (0, 100)], [1.0, 1.0, 2.0]),
            ("fractional_rate", 0.5, [(0, 1)], [1.0]),
        ]
    )
    def test_waits_to_hold_the_rate(
        self, _name: str, rate: float, calls: list[tuple[float, int]], sleeps: list[float]
    ) -> None:
        clock = _FakeClock()
        throttle = Throttle(rate, clock=clock, sleep=clock.sleep)

        for elapsed, rows in calls:
            clock.now += elapsed
            throttle.sent(rows)

        assert clock.sleeps == sleeps

    @parameterized.expand(
        [("zero", 0), ("negative", -1), ("nan", math.nan), ("infinity", math.inf), ("negative_infinity", -math.inf)]
    )
    def test_refuses_a_rate_that_is_not_finite_and_positive(self, _name: str, rate: float) -> None:
        with self.assertRaises(ValueError):
            Throttle(rate)


class _BackfillTest(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        rollout.reset_caches()
        self.addCleanup(rollout.reset_caches)
        self.enrolled: dict[int, list[str]] = {}
        # Teams whose next flag evaluation fails, with the number of failures left.
        self.flag_failures: dict[int, int] = {}
        for name, value in (
            ("setup", MagicMock(return_value=MagicMock(disabled=False))),
            ("get_feature_flag_result", MagicMock(side_effect=self._flag_result)),
            ("feature_flag_definitions", MagicMock(return_value=[])),
        ):
            patcher = patch.object(rollout.posthoganalytics, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _flag_result(self, key: str, distinct_id: str, *, groups: dict[str, str], **kwargs: Any) -> FeatureFlagResult:
        team_id = int(groups["project"])
        if self.flag_failures.get(team_id):
            self.flag_failures[team_id] -= 1
            raise requests.ConnectionError("flags endpoint unreachable")
        kinds = self.enrolled.get(team_id)
        return FeatureFlagResult(
            key=key, enabled=kinds is not None, variant=None, payload={"kinds": kinds or []}, reason=None
        )

    def _team(self) -> Team:
        organization = Organization.objects.create(name="Other")
        project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=organization)
        return Team.objects.create(id=project.id, project=project, organization=organization)

    def _row(self, team: Team | None = None, **fields: Any) -> Integration:
        return Integration.objects.create(
            team=team or self.team, **{"kind": "slack", "sensitive_config": {"access_token": SECRET}, **fields}
        )


class TestBackfill(_BackfillTest):
    def setUp(self) -> None:
        super().setUp()
        task_patch = patch.object(backfill_module, "mirror_integration_rows_batch")
        self.task = task_patch.start()
        self.addCleanup(task_patch.stop)
        self.clock = _FakeClock()
        self.throttle = Throttle(50, clock=self.clock, sleep=self.clock.sleep)

    def _enqueued(self) -> list[tuple[int, str, list[int]]]:
        return [call.args for call in self.task.delay.call_args_list]

    def _backfill(self, **kwargs: Any) -> backfill_module.BackfillSummary:
        return backfill(**{"kinds": ["slack"], "throttle": self.throttle, **kwargs})

    @parameterized.expand(
        [
            ("kind_listed", ["slack"], True),
            ("all_kinds", ["*"], True),
            ("other_kind_only", ["github"], False),
            ("no_kinds", [], False),
            ("flag_off", None, False),
        ]
    )
    def test_enqueues_only_rows_of_teams_enrolled_for_the_kind(
        self, _name: str, other_team_kinds: list[str] | None, other_team_enrolled: bool
    ) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        if other_team_kinds is not None:
            self.enrolled[other_team.id] = other_team_kinds
        mine = [self._row().id, self._row().id]
        theirs = [self._row(other_team).id]
        self._row(kind="github")

        summary = self._backfill()

        expected = [(self.team.id, "slack", mine)]
        if other_team_enrolled:
            expected.append((other_team.id, "slack", theirs))
        assert self._enqueued() == expected
        counts = summary.kinds["slack"]
        assert (counts.scanned, counts.enqueued, counts.skipped) == (
            3,
            3 if other_team_enrolled else 2,
            0 if other_team_enrolled else 1,
        )

    @parameterized.expand([("one_page", 1000), ("many_pages", 7), ("page_of_one", 1)])
    def test_pages_every_row_once_in_tasks_of_at_most_100_ids_of_one_team(self, _name: str, page_size: int) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        self.enrolled[other_team.id] = ["slack"]
        rows = Integration.objects.bulk_create(
            [
                Integration(team=other_team if index % 6 == 0 else self.team, kind="slack", integration_id=str(index))
                for index in range(150)
            ]
        )
        mine = sorted(row.id for row in rows if row.team_id == self.team.id)
        theirs = sorted(row.id for row in rows if row.team_id == other_team.id)

        with patch.object(backfill_module, "PAGE_SIZE", page_size):
            summary = self._backfill()

        assert len(mine) == 125
        enqueued = self._enqueued()
        assert all(len(ids) <= 100 for _, _, ids in enqueued)
        assert [i for team_id, _, ids in enqueued if team_id == self.team.id for i in ids] == mine
        assert [i for team_id, _, ids in enqueued if team_id == other_team.id for i in ids] == theirs
        assert (summary.kinds["slack"].enqueued, summary.kinds["slack"].tasks) == (150, len(enqueued))
        if page_size == 1000:
            assert [ids for team_id, _, ids in enqueued if team_id == self.team.id] == [mine[:100], mine[100:]]
            assert len(enqueued) == 3

    def test_enqueues_each_page_before_reading_the_next(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        legacy_ids = [self._row().id for _ in range(5)]
        seen: list[tuple[int | None, int]] = []

        def progress(kind: str, counts: backfill_module.KindCounts, summary: backfill_module.BackfillSummary) -> None:
            seen.append((counts.last_id, len(self.task.delay.call_args_list)))

        with patch.object(backfill_module, "PAGE_SIZE", 2):
            self._backfill(progress=progress)

        assert seen == [(legacy_ids[1], 1), (legacy_ids[3], 2), (legacy_ids[4], 3)]

    def test_after_id_reads_only_later_rows(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        first, second, third = (self._row().id for _ in range(3))

        summary = self._backfill(after_id=first)

        assert self._enqueued() == [(self.team.id, "slack", [second, third])]
        assert (summary.kinds["slack"].scanned, summary.kinds["slack"].last_id) == (2, third)

    def test_team_filter_selects_only_those_teams(self) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["*"]
        self.enrolled[other_team.id] = ["*"]
        self._row()
        theirs = self._row(other_team).id

        summary = self._backfill(team_ids=[other_team.id])

        assert self._enqueued() == [(other_team.id, "slack", [theirs])]
        assert summary.kinds["slack"].scanned == 1

    def test_throttles_to_the_row_rate(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        Integration.objects.bulk_create([Integration(team=self.team, kind="slack") for _ in range(250)])

        self._backfill()

        assert [len(ids) for _, _, ids in self._enqueued()] == [100, 100, 50]
        assert self.clock.sleeps == [1.0, 2.0, 1.0]

    def test_dry_run_counts_without_enqueuing_or_waiting(self) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        for _ in range(3):
            self._row()
        self._row(other_team)

        summary = self._backfill(dry_run=True)

        assert self.task.delay.call_args_list == []
        assert self.clock.sleeps == []
        counts = summary.kinds["slack"]
        assert (summary.dry_run, counts.enqueued, counts.tasks, counts.skipped) == (True, 3, 1, 1)

    @parameterized.expand([("enqueue", False), ("dry_run", True)])
    def test_command_writes_unreadable_key_names_of_enrolled_rows(self, _name: str, dry_run: bool) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        self._row()
        nested = self._row(sensitive_config={"oauth": {"refresh_token": CIPHERTEXT}, "access_token": CIPHERTEXT})
        blob = self._row(sensitive_config="not-a-json-object")
        self._row(other_team, sensitive_config={"access_token": CIPHERTEXT})
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "unreadable.csv"
        out = StringIO()

        with patch.object(backfill_module, "Throttle", return_value=self.throttle):
            call_command(
                "backfill_integrations_to_service",
                "--kind=slack",
                f"--unreadable-csv={path}",
                *(["--dry-run"] if dry_run else []),
                stdout=out,
            )

        text = path.read_text()
        assert CIPHERTEXT not in text and SECRET not in text
        assert list(csv.reader(StringIO(text))) == [
            ["team_id", "legacy_id", "kind", "keys"],
            [str(self.team.id), str(nested.id), "slack", "access_token;oauth"],
            [str(self.team.id), str(blob.id), "slack", "__all__"],
        ]
        verb = "would enqueue" if dry_run else "enqueued"
        last_id = Integration.objects.order_by("id").values_list("id", flat=True).last()
        assert out.getvalue().splitlines() == [
            f"slack: through id {last_id}, scanned 4, {verb} 3 rows so far",
            f"slack: scanned 4, {verb} 3 rows in 1 tasks, skipped 1 (team not enrolled), 2 with unreadable keys",
            f"Total: {verb} 3 rows, skipped 1 rows",
            f"Rows with unreadable keys: {path}",
        ]
        assert len(self.task.delay.call_args_list) == (0 if dry_run else 1)

    def test_command_reports_counts_per_kind(self) -> None:
        self.enrolled[self.team.id] = ["github"]
        slack = self._row().id
        github = self._row(kind="github").id
        out = StringIO()

        with patch.object(backfill_module, "Throttle", return_value=self.throttle):
            call_command("backfill_integrations_to_service", "--kind=slack", "--kind=github", stdout=out)

        assert out.getvalue().splitlines() == [
            f"slack: through id {slack}, scanned 1, enqueued 0 rows so far",
            f"github: through id {github}, scanned 1, enqueued 1 rows so far",
            "slack: scanned 1, enqueued 0 rows in 0 tasks, skipped 1 (team not enrolled)",
            "github: scanned 1, enqueued 1 rows in 1 tasks, skipped 0 (team not enrolled)",
            "Total: enqueued 1 rows, skipped 1 rows",
        ]

    def test_command_does_not_skip_rows_whose_flag_evaluation_failed(self) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        self.enrolled[other_team.id] = ["slack"]
        self.flag_failures[other_team.id] = 1
        mine = self._row().id
        theirs = self._row(other_team).id
        out = StringIO()

        with patch.object(backfill_module, "Throttle", return_value=self.throttle), self.assertRaises(CommandError):
            call_command("backfill_integrations_to_service", "--kind=slack", stdout=out)

        assert self._enqueued() == [(self.team.id, "slack", [mine])]
        assert out.getvalue().splitlines() == [
            f"slack: through id {theirs}, scanned 2, enqueued 1 rows so far",
            "slack: scanned 2, enqueued 1 rows in 1 tasks, skipped 0 (team not enrolled), 1 not checked (flag evaluation failed)",
            "Total: enqueued 1 rows, skipped 0 rows",
        ]

    def test_command_reports_counts_and_where_to_resume_when_interrupted(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        first, second = self._row().id, self._row().id
        self.task.delay.side_effect = [None, KeyboardInterrupt()]
        out, err = StringIO(), StringIO()

        with (
            patch.object(backfill_module, "PAGE_SIZE", 1),
            patch.object(backfill_module, "Throttle", return_value=self.throttle),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("backfill_integrations_to_service", "--kind=slack", stdout=out, stderr=err)

        assert [call.args[2] for call in self.task.delay.call_args_list] == [[first], [second]]
        assert out.getvalue().splitlines() == [f"slack: through id {first}, scanned 1, enqueued 1 rows so far"]
        assert "So far: enqueued 2 rows, skipped 0 rows, 0 not checked." in err.getvalue()
        assert f"--kind=slack and the kinds after it, and --after-id={first}" in err.getvalue()

    def test_command_refuses_a_negative_after_id(self) -> None:
        with self.assertRaises(CommandError):
            call_command("backfill_integrations_to_service", "--kind=slack", "--after-id=-1")

    @parameterized.expand(
        [("zero", "0"), ("negative", "-5"), ("nan", "nan"), ("infinity", "inf"), ("overflow", "1e309")]
    )
    def test_command_refuses_a_rate_that_is_not_finite_and_positive(self, _name: str, rate: str) -> None:
        with self.assertRaises(CommandError):
            call_command("backfill_integrations_to_service", "--kind=slack", f"--rows-per-second={rate}")
        assert self.task.delay.call_args_list == []


class _StubTest(_BackfillTest):
    def setUp(self) -> None:
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key_path, public_key = write_signing_key(directory.name)
        settings_override = override_settings(
            CREDENTIALS_SERVICE_URL=URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.stub = CredentialsServiceStub(FakeBackend(), public_key)
        session_patch = patch("posthog.integrations.backend.service_transport.internal_requests", self.stub)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        # An eager retry runs inline. With propagation on, the second retry raises `Retry` out of the test.
        conf = mirror_integration_rows_batch._get_app().conf
        self.addCleanup(conf.__setitem__, "task_eager_propagates", conf.get("task_eager_propagates"))
        conf["task_eager_propagates"] = False

    def _sent(self) -> list[list[int]]:
        return [[row["legacy_id"] for row in body["rows"]] for body in self.stub.mirror_bodies]


class TestMirrorIntegrationRowsBatch(_StubTest):
    def _run(self, legacy_ids: list[int], *, team_id: int | None = None, retries: int = 0) -> None:
        kwargs = {"team_id": team_id or self.team.id, "kind": "slack", "legacy_ids": legacy_ids}
        result = mirror_integration_rows_batch.apply(kwargs=kwargs, retries=retries, throw=False)
        assert result.successful(), result.traceback

    def test_sends_many_rows_in_one_request_with_origin_backfill(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        rows = [self._row(integration_id=f"T{index}") for index in range(3)]
        gone = self._row()
        gone_id = gone.id
        gone.delete()
        created_before = _rows_metric("created")

        self._run([*(row.id for row in rows), gone_id])

        assert self._sent() == [[*(row.id for row in rows), gone_id]]
        [body] = self.stub.mirror_bodies
        assert (body["origin"], body["force"]) == ("backfill", False)
        assert self.stub.mirrored[rows[0].id]["sensitive_config"] == {"access_token": SECRET}
        assert self.stub.mirrored[gone_id]["deleted"] is True
        assert _rows_metric("created") == created_before + 3

    @parameterized.expand(
        [
            ("flag_off", None, URL, "dual_write_off"),
            ("other_kind", ["github"], URL, "dual_write_off"),
            ("no_service_url", ["slack"], "", None),
        ]
    )
    def test_sends_nothing_when_the_team_is_not_enrolled_or_there_is_no_service(
        self, _name: str, kinds: list[str] | None, url: str, outcome: str | None
    ) -> None:
        if kinds is not None:
            self.enrolled[self.team.id] = kinds
        legacy_ids = [self._row().id, self._row().id]
        before = _rows_metric(outcome) if outcome else 0.0

        with override_settings(CREDENTIALS_SERVICE_URL=url):
            self._run(legacy_ids)

        assert self.stub.calls == []
        if outcome:
            assert _rows_metric(outcome) == before + 2

    def test_reads_the_flag_past_the_cache(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        assert rollout.dual_write_enabled(self.team.id, "slack")
        del self.enrolled[self.team.id]
        before = _rows_metric("dual_write_off")

        self._run([self._row().id])

        assert self.stub.calls == []
        assert _rows_metric("dual_write_off") == before + 1

    @parameterized.expand([("flag_evaluation_failed", "flag_unavailable"), ("database_failover", "database")])
    def test_a_failed_enrollment_check_retries_the_batch(self, name: str, reason: str) -> None:
        self.enrolled[self.team.id] = ["slack"]
        legacy_ids = [self._row().id, self._row().id]
        retries_before = _retries_metric(reason)
        if name == "flag_evaluation_failed":
            self.flag_failures[self.team.id] = 1
            self._run(legacy_ids)
        else:
            load_teams = rollout._load_teams
            failures = [OperationalError("server closed the connection")]

            def flaky_load_teams(team_ids: list[int]) -> Any:
                if failures:
                    raise failures.pop()
                return load_teams(team_ids)

            with patch.object(rollout, "_load_teams", side_effect=flaky_load_teams):
                self._run(legacy_ids)

        assert self._sent() == [legacy_ids]
        assert _retries_metric(reason) == retries_before + 1

    def test_an_invalid_row_does_not_hold_back_the_others(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        first, invalid, last = self._row().id, self._row(errors="x" * 10_001).id, self._row().id
        failed_before = _rows_metric("failed")

        self._run([first, invalid, last])

        assert self._sent() == [[first], [last]]
        assert invalid not in self.stub.mirrored
        assert {first, last} <= set(self.stub.mirrored)
        assert _rows_metric("failed") == failed_before + 1

    def test_a_failed_repair_retries_only_that_row(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        holder, done, conflicted = self._row().id, self._row().id, self._row().id
        self.stub.mirror_answers[conflicted] = [{"outcome": "conflict", "conflicting_legacy_id": holder}]
        request = self.stub.request
        mirror_requests = 0

        def fail_the_repair(method: str, url: str, **kwargs: Any) -> requests.Response:
            nonlocal mirror_requests
            if url.endswith("/mirror"):
                mirror_requests += 1
                if mirror_requests == 2:
                    raise requests.Timeout()
            return request(method, url, **kwargs)

        with patch.object(self.stub, "request", side_effect=fail_the_repair):
            self._run([done, conflicted])

        assert self._sent() == [[done, conflicted], [conflicted]]
        assert {done, conflicted} <= set(self.stub.mirrored)

    def test_refused_row_is_skipped_and_the_others_are_sent(self) -> None:
        other_team = self._team()
        self.enrolled[self.team.id] = ["slack"]
        mine = self._row().id
        theirs = self._row(other_team).id
        refused_before = _rows_metric("team_mismatch")

        self._run([mine, theirs])

        assert self._sent() == [[mine]]
        assert theirs not in self.stub.mirrored
        assert _rows_metric("team_mismatch") == refused_before + 1

    def test_key_conflict_repairs_the_stale_holder_then_sends_the_row(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        holder = self._row(integration_id="T1")
        self._run([holder.id])
        Integration.objects.filter(id=holder.id).update(integration_id="T2")
        row = self._row(integration_id="T1")
        self.stub.mirror_bodies.clear()

        self._run([row.id])

        assert self._sent() == [[row.id], [row.id], [holder.id], [row.id]]
        assert (self.stub.mirrored[holder.id]["integration_id"], self.stub.mirrored[row.id]["integration_id"]) == (
            "T2",
            "T1",
        )

    def test_retry_sends_only_the_rows_that_lost_a_race(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        done, raced = self._row().id, self._row().id
        self.stub.mirror_answers[raced] = [LOST_RACE, LOST_RACE]

        self._run([done, raced])

        assert self._sent() == [[done, raced], [raced], [raced]]
        assert self.stub.mirrored[raced]["deleted"] is False

    def test_retry_after_an_unavailable_service_sends_the_whole_batch(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        legacy_ids = [self._row().id, self._row().id]
        self.stub.failures = [requests.Timeout()]
        retries_before = REGISTRY.get_sample_value("integrations_mirror_task_retries_total", {"reason": "unavailable"})

        self._run(legacy_ids)

        assert self._sent() == [legacy_ids]
        assert set(legacy_ids) <= set(self.stub.mirrored)
        assert (
            REGISTRY.get_sample_value("integrations_mirror_task_retries_total", {"reason": "unavailable"})
            == (retries_before or 0.0) + 1
        )

    def test_gives_up_on_the_last_attempt_counting_each_reason(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        holder, raced, conflicted = self._row().id, self._row().id, self._row().id
        self.stub.mirror_answers[raced] = [LOST_RACE, LOST_RACE]
        self.stub.mirror_answers[conflicted] = [{"outcome": "conflict", "conflicting_legacy_id": holder}] * 3
        before = {reason: _give_ups(reason) for reason in ("concurrent_write", "key_conflict")}

        self._run([raced, conflicted], retries=mirror_integration_rows_batch.max_retries)

        assert self._sent() == [[raced, conflicted], [raced], [conflicted], [holder], [conflicted]]
        assert {reason: _give_ups(reason) - count for reason, count in before.items()} == {
            "concurrent_write": 1,
            "key_conflict": 1,
        }


class TestBackfillEndToEnd(_StubTest):
    def test_second_run_sends_the_same_rows_and_gets_unchanged(self) -> None:
        self.enrolled[self.team.id] = ["slack"]
        legacy_ids = [self._row(integration_id=f"T{index}").id for index in range(3)]
        throttle = Throttle(50, clock=_FakeClock(), sleep=lambda _: None)

        backfill(kinds=["slack"], throttle=throttle)
        first = list(self.stub.mirror_bodies)
        unchanged_before = _rows_metric("unchanged")
        backfill(kinds=["slack"], throttle=throttle)

        assert self.stub.mirror_bodies == first * 2
        assert [row["legacy_id"] for row in first[0]["rows"]] == legacy_ids
        assert _rows_metric("unchanged") == unchanged_before + 3
