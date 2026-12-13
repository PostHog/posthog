import contextlib
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.utils import timezone

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.async_deletion import AsyncDeletion, DeletionType
from posthog.models.person import Person
from posthog.models.person.bulk_delete import (
    DeletionRun,
    PersonDeletionStep,
    PersonTombstoneFailed,
    _start_recording_workflow_batches,
    _start_recording_workflows,
    delete_persons_profile,
    process_queued_person_deletion,
    queue_event_deletion_by_uuid,
    queue_person_event_deletion,
    queue_person_recording_deletion,
    resolve_persons_for_deletion,
    tombstone_persons,
)
from posthog.models.person.util import LifecycleDeleteOutcome, lifecycle_delete_op_id, tombstone_persons_via_lifecycle
from posthog.personhog_client.fake_client import get_active_fake
from posthog.test.persons import create_person, tombstone_person


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _rpc():
    return patch(
        "posthog.models.person.bulk_delete.tombstone_persons_via_lifecycle", wraps=tombstone_persons_via_lifecycle
    )


def _saga_calls():
    return [call for call in get_active_fake().calls if call.method == "lifecycle.delete_persons"]


def _saga_batches():
    return [list(call.request.person_ids) for call in _saga_calls()]


def _person_with_distinct_ids(*distinct_ids: str) -> Person:
    # Unsaved Person with distinct_ids cached, so reads stay in-memory in the async fan-out.
    person = Person()
    person._distinct_ids = list(distinct_ids)
    return person


class ResolvePersonsTests(BaseTest):
    def test_resolves_by_uuid(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        result = resolve_persons_for_deletion(self.team.pk, uuids=[str(p.uuid)], distinct_ids=None)
        assert [r.uuid for r in result] == [p.uuid]

    def test_resolves_by_distinct_id(self):
        p = create_person(team=self.team, distinct_ids=["did-x"], properties={})
        result = resolve_persons_for_deletion(self.team.pk, uuids=None, distinct_ids=["did-x"])
        assert [r.uuid for r in result] == [p.uuid]

    def test_uuids_take_precedence_over_distinct_ids(self):
        p1 = create_person(team=self.team, distinct_ids=["d1"], properties={})
        create_person(team=self.team, distinct_ids=["d2"], properties={})
        result = resolve_persons_for_deletion(self.team.pk, uuids=[str(p1.uuid)], distinct_ids=["d2"])
        assert {r.uuid for r in result} == {p1.uuid}

    def test_resolved_person_has_distinct_ids(self):
        p = create_person(team=self.team, distinct_ids=["a", "b"], properties={})
        [resolved] = resolve_persons_for_deletion(self.team.pk, uuids=[str(p.uuid)], distinct_ids=None)
        assert sorted(resolved.distinct_ids) == ["a", "b"]

    def test_without_distinct_ids_keeps_only_the_requested_ids_that_matched(self):
        p = create_person(team=self.team, distinct_ids=["a", "b", "c"], properties={})
        [resolved] = resolve_persons_for_deletion(
            self.team.pk, uuids=None, distinct_ids=["a", "b", "ghost"], with_distinct_ids=False
        )
        assert resolved.uuid == p.uuid
        assert sorted(resolved.distinct_ids) == ["a", "b"]

    def test_returns_empty_when_neither(self):
        assert resolve_persons_for_deletion(self.team.pk, uuids=None, distinct_ids=None) == []


class QueueEventDeletionTests(BaseTest):
    def test_creates_one_async_deletion_per_person(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        queue_person_event_deletion(self.team.pk, [p], actor=self.user)
        assert (
            AsyncDeletion.objects.filter(
                team_id=self.team.pk, deletion_type=DeletionType.Person, key=str(p.uuid)
            ).count()
            == 1
        )

    def test_ignores_duplicate_queueing(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        queue_person_event_deletion(self.team.pk, [p], actor=self.user)
        queue_person_event_deletion(self.team.pk, [p], actor=self.user)
        assert AsyncDeletion.objects.filter(team_id=self.team.pk).count() == 1

    def test_repeat_request_moves_a_pending_deletion_forward(self):
        # The person arm only deletes events ingested at or before created_at, so a second request
        # that kept the first one's created_at would leave the events captured in between.
        person_uuid = str(uuid4())
        queue_event_deletion_by_uuid(self.team.pk, [person_uuid], actor=self.user)
        first_request_at = timezone.now() - timedelta(days=2)
        AsyncDeletion.objects.filter(team_id=self.team.pk).update(created_at=first_request_at)

        queue_event_deletion_by_uuid(self.team.pk, [person_uuid], actor=self.user)

        deletion = AsyncDeletion.objects.get(team_id=self.team.pk, key=person_uuid)
        assert deletion.created_at > first_request_at
        assert deletion.delete_verified_at is None

    def test_repeat_request_after_verification_queues_the_deletion_again(self):
        person_uuid = str(uuid4())
        queue_event_deletion_by_uuid(self.team.pk, [person_uuid], actor=self.user)
        first_request_at = timezone.now() - timedelta(days=7)
        AsyncDeletion.objects.filter(team_id=self.team.pk).update(
            created_at=first_request_at, delete_verified_at=first_request_at + timedelta(days=1)
        )

        queue_event_deletion_by_uuid(self.team.pk, [person_uuid], actor=self.user)

        deletion = AsyncDeletion.objects.get(team_id=self.team.pk, key=person_uuid)
        assert deletion.created_at > first_request_at
        assert deletion.delete_verified_at is None

    def test_repeat_request_leaves_other_deletions_alone(self):
        queued, other_person = str(uuid4()), str(uuid4())
        queue_event_deletion_by_uuid(self.team.pk, [queued, other_person], actor=self.user)
        AsyncDeletion.objects.create(deletion_type=DeletionType.Team, team_id=self.team.pk, key=str(self.team.pk))
        verified_at = timezone.now() - timedelta(days=1)
        AsyncDeletion.objects.filter(team_id=self.team.pk).update(
            created_at=verified_at, delete_verified_at=verified_at
        )

        queue_event_deletion_by_uuid(self.team.pk, [queued], actor=self.user)

        for key in (other_person, str(self.team.pk)):
            row = AsyncDeletion.objects.get(team_id=self.team.pk, key=key)
            assert (row.created_at, row.delete_verified_at) == (verified_at, verified_at)


class DeletePersonsProfileTests(BaseTest):
    @parameterized.expand(
        [
            ("not_committed", False, False),
            ("committed_before_failing", True, False),
            ("committed_but_the_check_fails_too", True, True),
        ]
    )
    def test_a_failed_saga_call_counts_only_the_persons_it_did_not_commit(self, _name, committed, check_fails):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})

        def delete_then_fail(*args, **kwargs):
            if committed:
                tombstone_persons_via_lifecycle(*args, **kwargs)
            raise RuntimeError("personhog down")

        check = (
            patch("posthog.models.person.bulk_delete.get_person_tombstones", side_effect=RuntimeError("still down"))
            if check_fails
            else contextlib.nullcontext()
        )
        with (
            patch("posthog.models.person.bulk_delete.tombstone_persons_via_lifecycle", side_effect=delete_then_fail),
            check,
        ):
            result = delete_persons_profile(self.team.pk, [p], actor=self.user, organization_id=self.organization.id)

        logged = ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk)).exists()
        if committed and not check_fails:
            assert result.deleted_count == 1
            assert result.failures == []
            assert logged
            return

        assert result.deleted_count == 0
        assert [(f.step, f.person_uuid) for f in result.failures] == [(PersonDeletionStep.TOMBSTONE_POSTGRES, p.uuid)]
        assert not logged
        if check_fails:
            assert result.failures[0].error.startswith("PersonTombstoneStateUnknown: RuntimeError: personhog down")

    @parameterized.expand(
        [
            # (name, budget, distinct IDs per person, persons per RPC call)
            ("each_over_budget_alone", 3, [2, 2, 2], [[0], [1], [2]]),
            ("exactly_at_budget_stays_together", 4, [2, 2, 2], [[0, 1], [2]]),
            ("wider_than_budget_goes_alone", 3, [1, 5, 1], [[0], [1], [2]]),
        ]
    )
    def test_splits_the_rpc_by_distinct_id_budget(self, _name, budget, widths, expected):
        persons = [
            create_person(team=self.team, distinct_ids=[f"d{i}-{j}" for j in range(width)], properties={})
            for i, width in enumerate(widths)
        ]
        with patch("posthog.models.person.bulk_delete.TOMBSTONE_DISTINCT_IDS_PER_RPC", budget):
            delete_persons_profile(self.team.pk, persons, actor=self.user)

        assert _saga_batches() == [[persons[i].pk for i in batch] for batch in expected]

    def test_reports_a_failed_activity_log_write_per_person_and_keeps_the_deletion(self):
        p1 = create_person(team=self.team, distinct_ids=["a"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["b"], properties={})
        with patch(
            "posthog.models.person.bulk_delete.bulk_log_activity", side_effect=RuntimeError("activity log down")
        ):
            result = delete_persons_profile(
                self.team.pk, [p1, p2], actor=self.user, organization_id=self.organization.id
            )
        assert result.deleted_count == 2
        assert [(f.step, f.person_uuid) for f in result.failures] == [
            (PersonDeletionStep.LOG_ACTIVITY, p1.uuid),
            (PersonDeletionStep.LOG_ACTIVITY, p2.uuid),
        ]
        assert result.errors == [p1.uuid, p2.uuid]

    def test_runs_the_saga_with_the_sorted_ids_and_leaves_the_clickhouse_rows_to_the_outbox(self):
        p1 = create_person(team=self.team, distinct_ids=["a"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["b", "c"], properties={})
        deleted_before = _sample("posthog_person_deletion_lifecycle_outcomes_total", outcome="deleted")
        with patch("posthog.models.person.util.publish_person_tombstone") as publish:
            result = delete_persons_profile(
                self.team.pk,
                [p2, p1],
                actor=self.user,
                organization_id=self.organization.id,
                run=DeletionRun(run_id="run-1", rpc_timeout=7.5),
            )

        assert result.deleted_count == 2
        assert result.failures == []
        [call] = _saga_calls()
        assert list(call.request.person_ids) == sorted([p1.pk, p2.pk])
        assert call.request.op_id == str(lifecycle_delete_op_id("run-1", self.team.pk, [p2.pk, p1.pk]))
        assert call.timeout == 7.5
        publish.assert_not_called()
        get_active_fake().assert_not_called("get_person_tombstones")
        logged = ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", activity="deleted")
        assert {(log.item_id, (log.detail or {})["context"]["person_version"]) for log in logged} == {
            (str(p1.pk), 1),
            (str(p2.pk), 1),
        }
        assert _sample("posthog_person_deletion_lifecycle_outcomes_total", outcome="deleted") == deleted_before + 2

    def test_a_retry_of_the_run_attaches_to_its_op_and_a_new_run_starts_another(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        counts = [
            delete_persons_profile(self.team.pk, [p], actor=self.user, run=DeletionRun(run_id=run_id)).deleted_count
            for run_id in ("run-1", "run-1", "run-2")
        ]

        # The retry is answered from the op's record; the new run starts an op that finds no live person.
        assert counts == [1, 1, 1]
        ops = [call.request.op_id for call in _saga_calls()]
        assert ops[0] == ops[1] != ops[2]
        assert [call.method for call in get_active_fake().calls if call.method == "get_person_tombstones"] == [
            "get_person_tombstones"
        ]
        assert get_active_fake()._persons_by_uuid[(self.team.pk, str(p.uuid))].version == 1

    def test_a_person_held_by_another_op_stays_live_and_fails_the_tombstone_step_until_the_next_attempt(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        get_active_fake().hold_lifecycle_mark(team_id=self.team.pk, person_id=p.pk)
        result = delete_persons_profile(
            self.team.pk,
            [p],
            actor=self.user,
            organization_id=self.organization.id,
            run=DeletionRun(run_id="task-1:0"),
        )
        with self.assertRaises(PersonTombstoneFailed) as raised:
            tombstone_persons(self.team.pk, [p])

        assert result.deleted_count == 0
        assert [(f.step, f.person_uuid) for f in result.failures] == [(PersonDeletionStep.TOMBSTONE_POSTGRES, p.uuid)]
        assert result.failures[0].error.startswith("PersonDeletionConflict")
        assert result.retryable_errors == [p.uuid]
        assert "PersonDeletionConflict" in str(raised.exception)
        assert not ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk)).exists()
        assert get_active_fake()._persons_by_uuid[(self.team.pk, str(p.uuid))].is_deleted is False

        get_active_fake().release_lifecycle_mark(team_id=self.team.pk, person_id=p.pk)
        replayed = delete_persons_profile(self.team.pk, [p], actor=self.user, run=DeletionRun(run_id="task-1:0"))
        retried = delete_persons_profile(self.team.pk, [p], actor=self.user, run=DeletionRun(run_id="task-1:1"))
        # The first op recorded the conflict, so only the next attempt's op id reaches the released person.
        assert (replayed.retryable_errors, retried.deleted_count) == ([p.uuid], 1)

    def test_a_deleted_person_without_a_version_is_still_counted_and_logged(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        get_active_fake().omit_lifecycle_person_version(team_id=self.team.pk, person_id=p.pk)
        result = delete_persons_profile(self.team.pk, [p], actor=self.user, organization_id=self.organization.id)

        assert (result.deleted_count, result.failures) == (1, [])
        [log] = ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk))
        assert (log.detail or {})["context"]["person_version"] is None
        assert get_active_fake()._persons_by_uuid[(self.team.pk, str(p.uuid))].is_deleted is True

    def test_a_person_tombstoned_before_the_saga_claimed_it_is_counted_from_its_tombstone(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        tombstone_person(self.team.pk, p.uuid)
        ghost = Person(id=10**9, uuid=uuid4(), team=self.team)
        ghost._distinct_ids = []
        result = delete_persons_profile(self.team.pk, [p, ghost], actor=self.user, organization_id=self.organization.id)

        assert (result.deleted_count, result.failures) == (1, [])
        [lookup] = [call for call in get_active_fake().calls if call.method == "get_person_tombstones"]
        assert set(lookup.request.person_uuids) == {str(p.uuid), str(ghost.uuid)}
        [log] = ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", activity="deleted")
        assert (log.item_id, (log.detail or {})["context"]["person_version"]) == (str(p.pk), 1)

    def test_a_failed_tombstone_lookup_for_an_unfound_person_drops_the_count_but_not_the_run(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        tombstone_person(self.team.pk, p.uuid)
        with (
            patch("posthog.models.person.bulk_delete.get_person_tombstones", side_effect=RuntimeError("replica down")),
        ):
            result = delete_persons_profile(self.team.pk, [p], actor=self.user, organization_id=self.organization.id)

        assert (result.deleted_count, result.failures) == (0, [])
        assert not ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk)).exists()

    def test_splits_a_batch_at_the_saga_person_cap(self):
        persons = [create_person(team=self.team, distinct_ids=[f"d{i}"], properties={}) for i in range(3)]
        with patch("posthog.models.person.bulk_delete.LIFECYCLE_DELETE_PERSONS_PER_RPC", 2):
            result = delete_persons_profile(self.team.pk, persons, actor=self.user)

        assert result.deleted_count == 3
        assert [len(call.request.person_ids) for call in _saga_calls()] == [2, 1]


class ProcessQueuedPersonDeletionTests(BaseTest):
    def test_walks_every_page_of_distinct_ids_deletes_the_person_and_logs_activity(self):
        p = create_person(team=self.team, distinct_ids=["a", "b", "c", "d", "e"], properties={})
        fake = get_active_fake()
        with (
            patch("posthog.models.person.bulk_delete.QUEUED_DELETION_DISTINCT_ID_PAGE_SIZE", 2),
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=True,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 1
        assert result.errors == []
        assert fake is not None
        fake.assert_called("get_distinct_ids_for_person", times=3)
        assert rpc.call_args.args[1] == {p.pk: p.uuid}
        log = ActivityLog.objects.get(team_id=self.team.pk, scope="Person", item_id=str(p.pk))
        assert log.activity == "deleted"
        assert log.was_impersonated is True

    def test_does_not_log_a_deletion_twice_when_a_stale_read_resolves_the_person_again(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        # The fake hides a tombstoned person, so leave it live and report the tombstone from the patch.
        stale_outcome = LifecycleDeleteOutcome(deleted={p.uuid: 1}, conflicts=[], not_found=[])
        with (
            patch("posthog.models.person.bulk_delete.tombstone_persons_via_lifecycle", return_value=stale_outcome),
        ):
            for _attempt in range(2):
                process_queued_person_deletion(
                    self.team.pk,
                    [str(p.uuid)],
                    delete_profile=True,
                    delete_recordings=False,
                    actor=self.user,
                    was_impersonated=False,
                    organization_id=self.organization.id,
                )
        assert ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk)).count() == 1

    @parameterized.expand(
        [
            # Entries written before deletions recorded their version match on the window alone.
            ("a_retry_of_an_unversioned_recent_deletion", timedelta(hours=1), None, [None]),
            ("a_new_deletion_after_an_unversioned_one", timedelta(hours=25), None, [None, 5]),
            ("a_retry_of_a_recent_deletion", timedelta(hours=1), 5, [5]),
            ("a_revived_person_deleted_again_the_same_day", timedelta(hours=1), 4, [4, 5]),
            ("the_same_version_outside_the_window", timedelta(hours=25), 5, [5, 5]),
        ]
    )
    def test_logs_a_deletion_once_per_deletion_of_the_person(
        self, _name: str, earlier_by: timedelta, earlier_version: int | None, logged_versions: list[int | None]
    ):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        ActivityLog.objects.create(
            team_id=self.team.pk,
            organization_id=self.organization.id,
            scope="Person",
            activity="deleted",
            item_id=str(p.pk),
            detail=None if earlier_version is None else {"context": {"person_version": earlier_version}},
            created_at=timezone.now() - earlier_by,
        )
        outcome = LifecycleDeleteOutcome(deleted={p.uuid: 5}, conflicts=[], not_found=[])
        with (
            patch("posthog.models.person.bulk_delete.tombstone_persons_via_lifecycle", return_value=outcome),
        ):
            process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        logs = ActivityLog.objects.filter(team_id=self.team.pk, scope="Person", item_id=str(p.pk)).order_by(
            "created_at"
        )
        assert [((log.detail or {}).get("context") or {}).get("person_version") for log in logs] == logged_versions

    def test_logs_deletion_without_a_user_when_the_actor_is_gone(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        process_queued_person_deletion(
            self.team.pk,
            [str(p.uuid)],
            delete_profile=True,
            delete_recordings=False,
            actor=None,
            was_impersonated=False,
            organization_id=self.organization.id,
        )
        log = ActivityLog.objects.get(team_id=self.team.pk, scope="Person", item_id=str(p.pk))
        assert log.user is None

    def test_failed_postgres_tombstone_is_named_and_not_logged_as_deleted(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        with patch(
            "posthog.models.person.bulk_delete.tombstone_persons_via_lifecycle",
            side_effect=RuntimeError("personhog down"),
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 0
        assert [(f.step, f.person_uuid) for f in result.failures] == [(PersonDeletionStep.TOMBSTONE_POSTGRES, p.uuid)]
        assert not ActivityLog.objects.filter(team_id=self.team.pk, scope="Person").exists()

    def test_skips_persons_that_no_longer_exist(self):
        with (
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(uuid4())],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 0
        assert result.errors == []
        rpc.assert_not_called()

    def test_failed_page_fetch_is_an_error_not_an_unbounded_fallback(self):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        with (
            patch(
                "posthog.models.person.bulk_delete._paginated_get_distinct_ids_for_person",
                side_effect=RuntimeError("personhog down"),
            ),
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 0
        assert [(f.step, f.person_uuid) for f in result.failures] == [(PersonDeletionStep.FETCH_DISTINCT_IDS, p.uuid)]
        assert "RuntimeError: personhog down" in result.failures[0].error
        rpc.assert_not_called()

    def test_unmatched_distinct_ids_queue_training_deletion_and_fail_without_a_person(self):
        with patch(
            "posthog.models.person.bulk_delete.queue_person_training_deletion", side_effect=RuntimeError("down")
        ) as training:
            result = process_queued_person_deletion(
                self.team.pk,
                [],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
                unmatched_distinct_ids=["ghost"],
            )
        training.assert_called_once_with(self.team.pk, ["ghost"])
        assert [(f.step, f.person_uuid) for f in result.failures] == [
            (PersonDeletionStep.QUEUE_TRAINING_DELETION, None)
        ]

    def test_resolve_failure_is_recorded_for_every_requested_person(self):
        uuids = [uuid4(), uuid4()]
        with patch(
            "posthog.models.person.bulk_delete._fetch_persons_by_uuids_via_personhog",
            side_effect=RuntimeError("personhog down"),
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(u) for u in uuids],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert [(f.step, f.person_uuid) for f in result.failures] == [
            (PersonDeletionStep.RESOLVE_PERSONS, u) for u in uuids
        ]

    @parameterized.expand(
        [
            ("training", "queue_person_training_deletion", PersonDeletionStep.QUEUE_TRAINING_DELETION),
            ("recordings", "_start_recording_workflows", PersonDeletionStep.QUEUE_RECORDING_DELETION),
        ]
    )
    def test_failed_prerequisite_step_is_named_and_blocks_the_profile_delete(self, _name, target, step):
        p = create_person(team=self.team, distinct_ids=["a"], properties={})
        patches = {
            "queue_person_training_deletion": patch("posthog.models.person.bulk_delete.queue_person_training_deletion"),
            "_start_recording_workflows": patch("posthog.models.person.bulk_delete._start_recording_workflows"),
        }
        patches[target] = patch(f"posthog.models.person.bulk_delete.{target}", side_effect=RuntimeError("down"))
        with (
            patches["queue_person_training_deletion"],
            patches["_start_recording_workflows"],
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=True,
                delete_recordings=True,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 0
        assert [(f.step, f.person_uuid) for f in result.failures] == [(step, p.uuid)]
        rpc.assert_not_called()

    def test_runs_the_steps_per_batch_once_the_distinct_id_cap_is_reached(self):
        p1 = create_person(team=self.team, distinct_ids=["a1", "a2"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["b1", "b2"], properties={})
        p3 = create_person(team=self.team, distinct_ids=["c1"], properties={})
        with (
            patch("posthog.models.person.bulk_delete.QUEUED_DELETION_DISTINCT_IDS_PER_BATCH", 4),
            patch("posthog.models.person.bulk_delete.TOMBSTONE_DISTINCT_IDS_PER_RPC", 3),
            patch("posthog.models.person.bulk_delete.queue_person_training_deletion") as training,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p1.uuid), str(p2.uuid), str(p3.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 3
        assert result.failures == []
        # p1 and p2 fill the cap together; p3 runs in a second, smaller batch. Training deletion is one call per batch,
        # while the tombstone RPC has its own smaller cap and splits the first batch.
        assert _saga_batches() == [[p1.pk], [p2.pk], [p3.pk]]
        assert [sorted(call.args[1]) for call in training.call_args_list] == [
            ["a1", "a2", "b1", "b2"],
            ["c1"],
        ]

    def test_releases_each_batch_of_distinct_id_strings_after_its_steps_run(self):
        p1 = create_person(team=self.team, distinct_ids=["a1", "a2"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["b1"], properties={})
        seen: list[Person] = []

        def capture(_team_id, persons, *_args, **_kwargs):
            seen.extend(persons)
            return 0

        with patch("posthog.models.person.bulk_delete._run_queued_deletion_steps", side_effect=capture):
            process_queued_person_deletion(
                self.team.pk,
                [str(p1.uuid), str(p2.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert {person.uuid for person in seen} == {p1.uuid, p2.uuid}
        assert all(person._distinct_ids is None for person in seen)

    def test_stops_isolating_training_failures_after_repeated_failures(self):
        persons = [create_person(team=self.team, distinct_ids=[f"d{i}"], properties={}) for i in range(5)]
        with (
            patch(
                "posthog.models.person.bulk_delete.queue_person_training_deletion", side_effect=RuntimeError("down")
            ) as training,
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid) for p in persons],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        # One flattened call, then per-person calls until the breaker trips; nobody is deleted.
        assert training.call_count == 1 + 3
        assert {f.person_uuid for f in result.failures} == {p.uuid for p in persons}
        assert {f.step for f in result.failures} == {PersonDeletionStep.QUEUE_TRAINING_DELETION}
        rpc.assert_not_called()

    def test_failed_training_deletion_for_one_person_does_not_block_the_others(self):
        p1 = create_person(team=self.team, distinct_ids=["bad"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["good"], properties={})

        def training(_team_id, distinct_ids):
            if "bad" in distinct_ids:
                raise RuntimeError("session lookup timed out")

        with (
            patch("posthog.models.person.bulk_delete.queue_person_training_deletion", side_effect=training),
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p1.uuid), str(p2.uuid)],
                delete_profile=True,
                delete_recordings=False,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 1
        assert [(f.step, f.person_uuid) for f in result.failures] == [
            (PersonDeletionStep.QUEUE_TRAINING_DELETION, p1.uuid)
        ]
        assert rpc.call_args.args[1] == {p2.pk: p2.uuid}

    def test_recordings_only_pages_distinct_ids_into_workflows_without_deleting(self):
        p = create_person(team=self.team, distinct_ids=["a", "b", "c"], properties={})
        # Snapshot at call time: the processor releases each person's IDs once its batch has run.
        started: list[list[str]] = []
        with (
            patch("posthog.models.person.bulk_delete.QUEUED_DELETION_DISTINCT_ID_PAGE_SIZE", 2),
            patch("posthog.models.person.bulk_delete.queue_person_training_deletion") as training,
            patch(
                "posthog.models.person.bulk_delete._start_recording_workflows",
                side_effect=lambda _t, persons, *_a: started.extend(sorted(p.distinct_ids) for p in persons),
            ),
            _rpc() as rpc,
        ):
            result = process_queued_person_deletion(
                self.team.pk,
                [str(p.uuid)],
                delete_profile=False,
                delete_recordings=True,
                actor=self.user,
                was_impersonated=False,
                organization_id=self.organization.id,
            )
        assert result.deleted_count == 0
        assert result.errors == []
        assert sorted(training.call_args.args[1]) == ["a", "b", "c"]
        assert started == [["a", "b", "c"]]
        rpc.assert_not_called()


class QueueRecordingDeletionTests(BaseTest):
    def test_skips_when_no_persons(self):
        with patch("posthog.models.person.bulk_delete.sync_connect") as conn:
            queue_person_recording_deletion(self.team.pk, [], actor=self.user)
            conn.assert_not_called()

    def test_queue_delegates_to_start_recording_workflows(self):
        p1 = create_person(team=self.team, distinct_ids=["a"], properties={})
        p2 = create_person(team=self.team, distinct_ids=["b"], properties={})
        with patch("posthog.models.person.bulk_delete._start_recording_workflows") as start:
            queue_person_recording_deletion(self.team.pk, [p1, p2], actor=self.user)
            start.assert_called_once()
            (_, persons, _, _) = start.call_args.args
            assert {p.uuid for p in persons} == {p1.uuid, p2.uuid}

    @parameterized.expand(
        [
            ("single_batch_under_limit", 3, 100, 1),
            ("splits_across_batch_boundary", 3, 2, 2),
            ("one_workflow_per_full_batch", 5, 2, 3),
        ]
    )
    def test_batches_persons_into_workflows(self, _name, num_persons, batch_size, expected_workflows):
        persons = [_person_with_distinct_ids(f"did-{i}") for i in range(num_persons)]
        client = MagicMock()
        client.start_workflow = AsyncMock()
        with (
            patch("posthog.models.person.bulk_delete.sync_connect", return_value=client),
            patch("posthog.models.person.bulk_delete._RECORDING_DELETION_PERSONS_PER_WORKFLOW", batch_size),
        ):
            _start_recording_workflows(self.team.pk, persons, self.user, "test reason")

        assert client.start_workflow.call_count == expected_workflows
        started_distinct_ids = {
            distinct_id for call in client.start_workflow.call_args_list for distinct_id in call.args[1].distinct_ids
        }
        assert started_distinct_ids == {f"did-{i}" for i in range(num_persons)}
        assert all(call.args[0] == "delete-recordings-with-person" for call in client.start_workflow.call_args_list)

    def test_skips_batch_with_no_distinct_ids(self):
        person = _person_with_distinct_ids()
        client = MagicMock()
        client.start_workflow = AsyncMock()
        with patch("posthog.models.person.bulk_delete.sync_connect", return_value=client):
            _start_recording_workflows(self.team.pk, [person], self.user, "test reason")
        client.start_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("packs_until_distinct_id_cap", [2, 2, 2], 4, 2),
            ("single_person_over_cap_is_split", [5, 1], 4, 3),
            ("wide_person_splits_into_capped_workflows", [9], 4, 3),
            ("every_distinct_id_own_workflow_when_cap_tiny", [2, 2], 1, 4),
        ]
    )
    def test_chunks_by_distinct_id_count(self, _name, distinct_id_counts, cap, expected_workflows):
        persons = [
            _person_with_distinct_ids(*[f"p{i}-d{j}" for j in range(count)])
            for i, count in enumerate(distinct_id_counts)
        ]
        client = MagicMock()
        client.start_workflow = AsyncMock()
        with (
            patch("posthog.models.person.bulk_delete.sync_connect", return_value=client),
            patch("posthog.models.person.bulk_delete._MAX_DISTINCT_IDS_PER_WORKFLOW", cap),
        ):
            _start_recording_workflows(self.team.pk, persons, self.user, "test reason")
        assert client.start_workflow.call_count == expected_workflows

    def test_a_failed_start_still_starts_and_reports_the_other_batches(self):
        client = MagicMock()
        client.start_workflow = AsyncMock(side_effect=[RuntimeError("temporal unavailable"), None])
        with (
            patch("posthog.models.person.bulk_delete.sync_connect", return_value=client),
            patch("posthog.models.person.bulk_delete.logger") as logger,
            self.assertRaises(RuntimeError),
        ):
            _start_recording_workflow_batches(self.team.pk, [["a"], ["b"]], "system", "test reason")

        assert client.start_workflow.call_count == 2
        [started] = [c.kwargs["id"] for c in client.start_workflow.call_args_list][1:]
        logger.warning.assert_called_once()
        assert logger.warning.call_args.kwargs["started_workflow_ids"] == [started]

    def test_refuses_to_start_a_workflow_with_an_empty_deleted_by(self):
        with patch("posthog.models.person.bulk_delete.sync_connect") as connect, self.assertRaises(ValueError):
            _start_recording_workflow_batches(self.team.pk, [["a"]], "", "test reason")
        connect.assert_not_called()

    def test_records_the_system_as_deleter_when_actor_missing(self):
        client = MagicMock()
        client.start_workflow = AsyncMock()
        with patch("posthog.models.person.bulk_delete.sync_connect", return_value=client):
            _start_recording_workflows(self.team.pk, [_person_with_distinct_ids("a")], None, "test reason")
        client.start_workflow.assert_called_once()
        assert client.start_workflow.call_args.args[1].config.deleted_by == "system"
