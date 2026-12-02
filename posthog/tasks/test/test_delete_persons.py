from datetime import datetime
from uuid import UUID, uuid4

from unittest.mock import patch

from django.test import SimpleTestCase

from celery.exceptions import Retry
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models.person import Person
from posthog.models.person.bulk_delete import PersonDeletionFailure, PersonDeletionStep, PersonProfileDeletionResult
from posthog.tasks.delete_persons import (
    MAX_DELETION_RETRIES,
    RETRY_BACKOFF_MAX_SECONDS,
    SLOT_DEFERRALS_BEFORE_ERROR,
    PersonDeletionIncomplete,
    delete_persons_async,
    queue_person_deletion,
)


def _person() -> Person:
    return Person(uuid=uuid4(), team_id=1)


class TestQueuePersonDeletion(SimpleTestCase):
    def test_splits_persons_across_tasks(self) -> None:
        persons = [_person() for _ in range(3)]
        with (
            patch("posthog.tasks.delete_persons.PERSONS_PER_DELETION_TASK", 2),
            patch("posthog.tasks.delete_persons.delete_persons_async.delay") as delay,
        ):
            queued = queue_person_deletion(
                1,
                persons,
                delete_profile=True,
                delete_recordings=False,
                actor=None,
                request=None,
                organization_id=None,
                unmatched_distinct_ids=["ghost"],
            )
        assert queued == 3
        assert [len(call.kwargs["person_uuids"]) for call in delay.call_args_list] == [2, 1]
        assert [uuid for call in delay.call_args_list for uuid in call.kwargs["person_uuids"]] == [
            str(p.uuid) for p in persons
        ]
        # Unmatched distinct IDs ride on the first chunk only.
        assert [call.kwargs["unmatched_distinct_ids"] for call in delay.call_args_list] == [["ghost"], []]

    def test_queues_a_task_for_unmatched_distinct_ids_when_no_person_resolved(self) -> None:
        with patch("posthog.tasks.delete_persons.delete_persons_async.delay") as delay:
            queued = queue_person_deletion(
                1,
                [],
                delete_profile=True,
                delete_recordings=False,
                actor=None,
                request=None,
                organization_id=None,
                unmatched_distinct_ids=["ghost"],
            )
        assert queued == 0
        delay.assert_called_once()
        assert delay.call_args.kwargs["person_uuids"] == []
        assert delay.call_args.kwargs["unmatched_distinct_ids"] == ["ghost"]

    @parameterized.expand(
        [
            ("no_persons", [], True, True),
            ("nothing_to_do", [_person()], False, False),
        ]
    )
    def test_queues_nothing_when_there_is_no_work(
        self, _name: str, persons: list[Person], delete_profile: bool, delete_recordings: bool
    ) -> None:
        with patch("posthog.tasks.delete_persons.delete_persons_async.delay") as delay:
            queued = queue_person_deletion(
                1,
                persons,
                delete_profile=delete_profile,
                delete_recordings=delete_recordings,
                actor=None,
                request=None,
                organization_id=None,
            )
        assert queued == 0
        delay.assert_not_called()


class TestDeletePersonsAsync(SimpleTestCase):
    def _run(self, result: PersonProfileDeletionResult | Exception, slot_deferrals: int = 0) -> None:
        with patch(
            "posthog.tasks.delete_persons.process_queued_person_deletion",
            side_effect=result if isinstance(result, Exception) else None,
            return_value=None if isinstance(result, Exception) else result,
        ):
            delete_persons_async.run(
                team_id=1,
                person_uuids=["a", "b"],
                delete_profile=False,
                delete_recordings=True,
                actor_id=None,
                organization_id="00000000-0000-0000-0000-00000000000a",
                was_impersonated=True,
                unmatched_distinct_ids=["ghost"],
                slot_deferrals=slot_deferrals,
            )

    def _attempt(self, retries: int) -> None:
        # An eager request runs Celery's own retry, so its max_retries check decides between a retry and giving up.
        delete_persons_async.push_request(retries=retries, called_directly=False, is_eager=True)
        self.addCleanup(delete_persons_async.pop_request)

    def test_passes_the_task_id_and_attempt_as_the_deletion_run(self) -> None:
        delete_persons_async.push_request(id="task-1", retries=2)
        self.addCleanup(delete_persons_async.pop_request)
        with patch(
            "posthog.tasks.delete_persons.process_queued_person_deletion",
            return_value=PersonProfileDeletionResult(deleted_count=2),
        ) as process:
            delete_persons_async.run(
                team_id=1,
                person_uuids=["a"],
                delete_profile=True,
                delete_recordings=False,
                actor_id=None,
                organization_id=None,
                was_impersonated=False,
            )
        assert process.call_args.kwargs["run_id"] == "task-1:2"

    def test_retries_only_the_failed_persons(self) -> None:
        failed = uuid4()
        result = PersonProfileDeletionResult(
            deleted_count=1,
            failures=[
                PersonDeletionFailure(
                    step=PersonDeletionStep.QUEUE_TRAINING_DELETION, person_uuid=failed, error="RuntimeError: x"
                ),
                # Deleted, only its publish failed: a retry would not find it, so it is left out.
                PersonDeletionFailure(
                    step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, person_uuid=uuid4(), error="TimeoutError"
                ),
            ],
        )
        with patch.object(delete_persons_async, "retry", side_effect=Retry("retry")) as retry:
            with self.assertRaises(Retry):
                self._run(result)
        kwargs = retry.call_args.kwargs["kwargs"]
        assert kwargs["person_uuids"] == [str(failed)]
        assert kwargs["delete_recordings"] is True
        assert kwargs["organization_id"] == "00000000-0000-0000-0000-00000000000a"
        assert kwargs["was_impersonated"] is True
        assert kwargs["unmatched_distinct_ids"] == []
        assert retry.call_args.kwargs["countdown"] == 60
        assert isinstance(retry.call_args.kwargs["exc"], PersonDeletionIncomplete)
        assert "queue_training_deletion=1" in str(retry.call_args.kwargs["exc"])

    def test_retries_the_unmatched_distinct_ids_when_their_training_step_failed(self) -> None:
        result = PersonProfileDeletionResult(
            deleted_count=0,
            failures=[
                PersonDeletionFailure(
                    step=PersonDeletionStep.QUEUE_TRAINING_DELETION, person_uuid=None, error="RuntimeError: x"
                )
            ],
        )
        with patch.object(delete_persons_async, "retry", side_effect=Retry("retry")) as retry:
            with self.assertRaises(Retry):
                self._run(result)
        kwargs = retry.call_args.kwargs["kwargs"]
        assert kwargs["person_uuids"] == []
        assert kwargs["unmatched_distinct_ids"] == ["ghost"]

    @parameterized.expand(
        [
            ("only_deferrals", []),
            (
                "deferrals_and_a_failure_after_deletion",
                [
                    PersonDeletionFailure(
                        step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, person_uuid=uuid4(), error="x"
                    )
                ],
            ),
        ]
    )
    def test_defers_persons_without_using_a_retry_even_after_the_last_failed_attempt(
        self, _name: str, failures: list[PersonDeletionFailure]
    ) -> None:
        deferred = uuid4()
        self._attempt(retries=MAX_DELETION_RETRIES)

        with self.assertRaises(Retry) as raised:
            self._run(PersonProfileDeletionResult(deleted_count=1, failures=failures, deferred=[deferred]))

        assert raised.exception.sig is not None
        kwargs = raised.exception.sig.kwargs
        assert (kwargs["person_uuids"], kwargs["unmatched_distinct_ids"], kwargs["slot_deferrals"]) == (
            [str(deferred)],
            [],
            1,
        )

    def test_deferred_chunks_do_not_all_come_back_at_the_same_moment(self) -> None:
        deferred = PersonProfileDeletionResult(deleted_count=0, deferred=[uuid4()])
        countdowns = []

        for _ in range(40):
            with patch.object(delete_persons_async, "retry", side_effect=Retry("retry")) as retry:
                with self.assertRaises(Retry):
                    self._run(deferred, slot_deferrals=SLOT_DEFERRALS_BEFORE_ERROR - 1)
            countdowns.append(retry.call_args.kwargs["countdown"])

        assert all(RETRY_BACKOFF_MAX_SECONDS // 2 <= countdown <= RETRY_BACKOFF_MAX_SECONDS for countdown in countdowns)
        assert len(set(countdowns)) > 1

    @parameterized.expand(
        [
            ("before_the_threshold", SLOT_DEFERRALS_BEFORE_ERROR - 1, False),
            ("at_the_threshold", SLOT_DEFERRALS_BEFORE_ERROR, True),
        ]
    )
    def test_a_long_starved_chunk_logs_an_error_naming_its_persons(
        self, _name: str, slot_deferrals: int, logs_error: bool
    ) -> None:
        deferred = uuid4()
        self._attempt(retries=slot_deferrals)
        starved_before = REGISTRY.get_sample_value("posthog_person_deletion_slot_starved_total") or 0.0

        with patch("posthog.tasks.delete_persons.logger") as log, self.assertRaises(Retry):
            self._run(PersonProfileDeletionResult(deleted_count=0, deferred=[deferred]), slot_deferrals=slot_deferrals)

        starved_after = REGISTRY.get_sample_value("posthog_person_deletion_slot_starved_total") or 0.0
        assert starved_after - starved_before == (1 if logs_error else 0)

        starved = [c for c in log.error.call_args_list if c.args == ("delete_persons_async starved of a batch slot",)]
        if logs_error:
            assert len(starved) == 1
            assert (starved[0].kwargs["team_id"], starved[0].kwargs["person_uuids"]) == (1, [str(deferred)])
        else:
            assert starved == []

    @parameterized.expand(
        [
            ("failures_before_the_last_attempt", "failures", False, Retry),
            ("failures_on_the_last_attempt", "failures", True, PersonDeletionIncomplete),
            ("crash_before_the_last_attempt", "crash", False, Retry),
            ("crash_on_the_last_attempt", "crash", True, RuntimeError),
        ]
    )
    def test_deferrals_do_not_count_against_the_failure_budget(
        self, _name: str, how: str, last_attempt: bool, expected: type[Exception]
    ) -> None:
        slot_deferrals = 2
        failed_attempts = MAX_DELETION_RETRIES if last_attempt else MAX_DELETION_RETRIES - 1
        self._attempt(retries=failed_attempts + slot_deferrals)
        failed = PersonProfileDeletionResult(
            deleted_count=0,
            failures=[
                PersonDeletionFailure(step=PersonDeletionStep.TOMBSTONE_POSTGRES, person_uuid=uuid4(), error="x")
            ],
        )

        with self.assertRaises(expected):
            self._run(RuntimeError("database down") if how == "crash" else failed, slot_deferrals=slot_deferrals)

    def test_retries_the_whole_chunk_when_the_task_crashes_before_recording_anything(self) -> None:
        crash = RuntimeError("database down")
        with patch.object(delete_persons_async, "retry", side_effect=Retry("retry")) as retry:
            with self.assertRaises(Retry):
                self._run(crash)
        assert retry.call_args.kwargs["exc"] is crash
        assert "kwargs" not in retry.call_args.kwargs

    @parameterized.expand(
        [
            ("crash_on_an_earlier_attempt", 2, "crash", None, None),
            ("crash_on_the_last_attempt", 3, "crash", ["a", "b"], ["ghost"]),
            ("failures_on_the_last_attempt", 3, "failures", ["00000000-0000-0000-0000-000000000001"], []),
            (
                "failures_and_deferrals_on_the_last_attempt",
                3,
                "failures_and_deferrals",
                ["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"],
                [],
            ),
        ]
    )
    def test_the_last_attempt_logs_every_person_it_leaves_undeleted(
        self, _name: str, retries: int, how: str, expected: list[str] | None, unmatched: list[str] | None
    ) -> None:
        failed = PersonProfileDeletionResult(
            deleted_count=1,
            failures=[
                PersonDeletionFailure(
                    step=PersonDeletionStep.QUEUE_TRAINING_DELETION,
                    person_uuid=UUID("00000000-0000-0000-0000-000000000001"),
                    error="x",
                )
            ],
            deferred=[UUID("00000000-0000-0000-0000-000000000002")] if how == "failures_and_deferrals" else [],
        )
        delete_persons_async.push_request(retries=retries)
        self.addCleanup(delete_persons_async.pop_request)
        with (
            patch.object(delete_persons_async, "retry", side_effect=Retry("retry")),
            patch("posthog.tasks.delete_persons.logger") as log,
        ):
            with self.assertRaises(Retry):
                self._run(RuntimeError("database down") if how == "crash" else failed)

        gave_up = [c for c in log.error.call_args_list if c.args == ("delete_persons_async gave up",)]
        if expected is None:
            assert gave_up == []
        else:
            assert len(gave_up) == 1
            assert gave_up[0].kwargs["person_uuids"] == expected
            assert (gave_up[0].kwargs["team_id"], gave_up[0].kwargs["delete_recordings"]) == (1, True)
            assert datetime.fromisoformat(gave_up[0].kwargs["gave_up_at"]).tzinfo is not None
            assert gave_up[0].kwargs["unmatched_distinct_ids"] == unmatched

    @parameterized.expand(
        [
            ("all_deleted", PersonProfileDeletionResult(deleted_count=2)),
            (
                "publish_failed_after_deletion",
                PersonProfileDeletionResult(
                    deleted_count=2,
                    failures=[
                        PersonDeletionFailure(
                            step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, person_uuid=uuid4(), error="x"
                        )
                    ],
                ),
            ),
            (
                "activity_log_failed_after_deletion",
                PersonProfileDeletionResult(
                    deleted_count=2,
                    failures=[
                        PersonDeletionFailure(step=PersonDeletionStep.LOG_ACTIVITY, person_uuid=uuid4(), error="x")
                    ],
                ),
            ),
        ]
    )
    def test_completes_quietly_when_every_person_is_deleted(
        self, _name: str, result: PersonProfileDeletionResult
    ) -> None:
        with patch.object(delete_persons_async, "retry") as retry:
            self._run(result)
        retry.assert_not_called()
