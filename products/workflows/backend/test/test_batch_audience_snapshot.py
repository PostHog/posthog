from datetime import UTC, datetime

from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from parameterized import parameterized
from rest_framework import exceptions

from posthog.errors import ClickHouseAtCapacity, ClickHouseQueryTimeOut
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded
from posthog.models.user import User

from products.cohorts.backend.models.cohort import Cohort
from products.workflows.backend.facade.enums import HogFlowBatchJobAudienceStatus, HogFlowBatchJobState
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob, HogFlowBatchJobAudienceMember
from products.workflows.backend.services import batch_audience
from products.workflows.backend.services.batch_audience_snapshot import (
    SnapshotMembers,
    _store_copied_members,
    get_audience_snapshot_page,
    request_audience_snapshot,
    resolve_audience_snapshot,
)
from products.workflows.backend.services.batch_jobs import set_batch_job_status
from products.workflows.backend.tasks.batch_jobs import resolve_batch_job_audience_snapshot

_ON = datetime(2026, 1, 1, tzinfo=UTC)
_NOT_FREE = {"key": "plan", "type": "person", "value": ["free"], "operator": "exact", "negation": True}

PERSON_IDS = [f"0197000{i}-0000-0000-0000-000000000000" for i in range(1, 8)]

QUERY = "products.workflows.backend.services.batch_audience_snapshot.get_batch_audience_person_ids_snapshot"
EXECUTE_QUERY = "products.workflows.backend.services.batch_audience.execute_hogql_query"
REPLACE_MEMBERS = "products.workflows.backend.services.batch_audience_snapshot._replace_audience_members"
RESOLVE_TASK = "products.workflows.backend.tasks.batch_jobs.resolve_batch_job_audience_snapshot.delay"
DELETE_TASK = "products.workflows.backend.tasks.batch_jobs.delete_batch_job_audience_snapshot.delay"
DISPATCH = (
    "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
)


@patch(DISPATCH)
class TestBatchAudienceSnapshot(TestCase):
    def setUp(self):
        super().setUp()
        _org, self.team, self.user = User.objects.bootstrap("Test org", "ben@posthog.com", None)
        self.hog_flow = HogFlow.objects.create(
            team=self.team,
            name="Test Flow",
            trigger={"type": "batch", "filters": {"properties": []}},
            actions=[{"id": "trigger_node", "name": "trigger", "type": "trigger", "config": {"type": "batch"}}],
        )

    def _job(self, **kwargs) -> HogFlowBatchJob:
        return HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, **kwargs)

    def _members(self, job: HogFlowBatchJob) -> list[str]:
        return [
            str(person_id)
            for person_id in HogFlowBatchJobAudienceMember.objects.for_team(self.team.pk)
            .filter(batch_job=job)
            .order_by("person_id")
            .values_list("person_id", flat=True)
        ]

    def test_request_starts_the_resolution_once_and_then_reports_its_status(self, _dispatch):
        job = self._job()

        with patch(RESOLVE_TASK) as mock_task, self.captureOnCommitCallbacks(execute=True):
            first = request_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key="email", max_audience_size=5
            )
            again = request_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key="email", max_audience_size=5
            )

        assert first.status == HogFlowBatchJobAudienceStatus.RESOLVING
        assert again.status == HogFlowBatchJobAudienceStatus.RESOLVING
        mock_task.assert_called_once_with(self.team.pk, str(job.id), "email", 5)

    @parameterized.expand(
        [
            ("ready", True, ["$host"]),
            ("still_resolving", False, []),
        ]
    )
    def test_a_ready_audience_names_the_test_account_filters_it_left_out(self, _dispatch, _name, resolved, expected):
        self.team.test_account_filters = [
            {"key": "$host", "type": "event", "value": "localhost", "operator": "is_not"},
            {"key": "email", "type": "person", "value": "@internal.example.com", "operator": "not_icontains"},
        ]
        self.team.save()
        job = self._job(
            audience_status=HogFlowBatchJobAudienceStatus.RESOLVING,
            filters={"properties": [], "filter_test_accounts": True},
        )
        if resolved:
            with patch(QUERY, return_value=PERSON_IDS):
                resolve_audience_snapshot(
                    team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
                )
        # The audience above already left `$host` out, so a later settings change can't change what the run reports.
        self.team.test_account_filters = [
            {"key": "$browser", "type": "event", "value": "Chrome", "operator": "is_not"},
        ]
        self.team.save()

        snapshot = request_audience_snapshot(
            team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=5
        )

        assert snapshot.skipped_test_account_filters == expected

    def test_resolve_stores_the_audience_and_marks_it_ready(self, _dispatch):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)

        with patch(QUERY, return_value=PERSON_IDS) as mock_query:
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key="email", max_audience_size=100
            )

        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.READY
        assert job.audience_size == len(PERSON_IDS)
        assert self._members(job) == PERSON_IDS
        assert mock_query.call_args.kwargs["dedupe_key"] == "email"
        # One past the cap, so an audience over the cap still trips the resolver's truncation warning.
        assert mock_query.call_args.kwargs["limit"] == 101
        # The whole audience runs under the long cap, not the interactive one.
        assert mock_query.call_args.kwargs["settings"].max_execution_time == 1200
        # A query that runs out of time must raise. A cut-short result would store a partial audience as ready.
        assert getattr(mock_query.call_args.kwargs["settings"], "timeout_overflow_mode", None) == "throw"

    @parameterized.expand(
        [
            ("timeout", ClickHouseQueryTimeOut(), "timed out after 20 minutes"),
            ("out_of_memory", ClickHouseQueryMemoryLimitExceeded(), "ran out of memory"),
            ("bad_filter", exceptions.ValidationError("Unknown property"), "Unknown property"),
            ("other", RuntimeError("connection reset"), "Audience query failed"),
        ]
    )
    def test_resolve_records_a_reason_the_customer_can_read_when_the_query_fails(
        self, _dispatch, _name, error, expected_reason
    ):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)

        with patch(QUERY, side_effect=error):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.FAILED
        assert expected_reason in (job.audience_error or "")
        assert "connection reset" not in (job.audience_error or "")

    def test_resolve_rejects_a_flag_condition_before_querying(self, _dispatch):
        job = self._job(
            audience_status=HogFlowBatchJobAudienceStatus.RESOLVING,
            filters={"properties": [{"key": "beta", "type": "flag", "value": "true", "operator": "exact"}]},
        )

        with patch(EXECUTE_QUERY) as mock_execute:
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        mock_execute.assert_not_called()
        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.FAILED
        assert "Feature flags can't be used" in (job.audience_error or "")

    @parameterized.expand(
        [
            ("never_calculated", {"last_calculation": None}, None),
            # A concurrent change can only be timed from inside the expansion, so the stub injects it there.
            ("first_calculation_finishes_meanwhile", {"last_calculation": None}, {"last_calculation": _ON}),
            ("static_cohort_turns_dynamic_meanwhile", {"is_static": True}, {"is_static": False}),
        ]
    )
    def test_resolve_fails_a_run_whose_cohort_has_not_calculated_and_stores_no_audience(
        self, _dispatch, _name, cohort_state, state_during_expansion
    ):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Plans",
            filters={"properties": {"type": "OR", "values": [{"type": "AND", "values": [_NOT_FREE]}]}},
            **cohort_state,
        )
        job = self._job(
            audience_status=HogFlowBatchJobAudienceStatus.RESOLVING,
            filters={"properties": [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]},
        )
        expand = batch_audience.replace_proxy_properties

        def expand_then_change(team, audience_filters):
            expanded = expand(team, audience_filters)
            if state_during_expansion:
                Cohort.objects.filter(pk=cohort.pk).update(**state_during_expansion)
            return expanded

        with patch.object(batch_audience, "replace_proxy_properties", side_effect=expand_then_change):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.FAILED
        assert "Can't send to this audience until every cohort in it has calculated" in (job.audience_error or "")
        assert self._members(job) == []

    def test_request_releases_the_claim_when_the_task_cannot_be_queued(self, _dispatch):
        job = self._job()

        with (
            patch(RESOLVE_TASK, side_effect=ConnectionError("broker unavailable")),
            self.assertRaises(ConnectionError),
        ):
            request_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=5
            )

        job.refresh_from_db()
        assert job.audience_status is None

    def test_resolve_drops_the_audience_of_a_run_that_ended_while_the_query_ran(self, _dispatch):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)

        def cancel_during_query(*_args, **_kwargs):
            HogFlowBatchJob.objects.filter(pk=job.pk).update(status=HogFlowBatchJobState.CANCELLED)
            return PERSON_IDS

        with patch(QUERY, side_effect=cancel_during_query):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.RESOLVING
        assert self._members(job) == []

    @parameterized.expand(
        [
            ("stores_an_audience", {"return_value": PERSON_IDS}),
            ("fails_its_query", {"side_effect": ClickHouseQueryTimeOut("timed out")}),
        ]
    )
    def test_a_redelivered_task_leaves_the_ready_audience_alone(self, _dispatch, _name, second_query):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)
        first_delivery = PERSON_IDS[:2]

        def first_delivery_publishes_during_the_query(*_args, **_kwargs):
            with patch(QUERY, return_value=first_delivery):
                resolve_audience_snapshot(
                    team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
                )
            if "side_effect" in second_query:
                raise second_query["side_effect"]
            return second_query["return_value"]

        with patch(QUERY, side_effect=first_delivery_publishes_during_the_query):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.READY
        assert job.audience_size == len(first_delivery)
        assert self._members(job) == first_delivery

    @parameterized.expand(
        [
            ("clickhouse_at_capacity", {"side_effect": ClickHouseAtCapacity()}, {}, "Audience query failed"),
            (
                "database_error_while_storing",
                {"return_value": PERSON_IDS},
                {"side_effect": DatabaseError("connection lost")},
                "Audience couldn't be saved",
            ),
        ]
    )
    def test_a_failure_that_clears_on_its_own_is_retried_and_the_last_retry_fails_the_audience(
        self, _dispatch, _name, query, replace_members, expected_reason
    ):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)

        with patch(QUERY, **query), patch(REPLACE_MEMBERS, **replace_members):
            with self.assertRaises(Exception):
                resolve_audience_snapshot(
                    team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
                )
            job.refresh_from_db()
            assert job.audience_status == HogFlowBatchJobAudienceStatus.RESOLVING

            last_attempt = resolve_batch_job_audience_snapshot.apply(
                args=(self.team.pk, str(job.id), None, 100),
                retries=resolve_batch_job_audience_snapshot.max_retries,
                throw=False,
            )

        assert last_attempt.failed()
        job.refresh_from_db()
        assert job.audience_status == HogFlowBatchJobAudienceStatus.FAILED
        assert expected_reason in (job.audience_error or "")

    def test_resolve_skips_a_run_that_already_ended(self, _dispatch):
        job = self._job(status=HogFlowBatchJobState.CANCELLED, audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)

        with patch(QUERY) as mock_query:
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        mock_query.assert_not_called()

    def test_pages_the_stored_audience_in_id_order(self, _dispatch):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)
        with patch(QUERY, return_value=PERSON_IDS):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )

        collected: list[str] = []
        cursor = None
        with patch(
            "products.workflows.backend.services.batch_audience_snapshot.person_audience_page_size", return_value=3
        ):
            while True:
                page = get_audience_snapshot_page(team_id=self.team.pk, batch_job_id=str(job.id), cursor=cursor)
                collected.extend(page.ids)
                if not page.has_more:
                    break
                cursor = page.ids[-1]

        assert collected == PERSON_IDS

    def _arms(self, job: HogFlowBatchJob, arms: list[str]) -> dict[str, str]:
        page = get_audience_snapshot_page(team_id=self.team.pk, batch_job_id=str(job.id), cursor=None, arms=arms)
        return dict(zip(page.ids, page.arms or []))

    @parameterized.expand(
        [
            # The cap keeps the first 20 by id, and the 21st pages last, so the resolver's cap drops and reports it.
            ("pilot", 20, ["held"], {"control": 2, "test": 2, "held": 17}),
            ("split", 20, ["control", "test"], {"control": 10, "test": 11}),
        ]
    )
    def test_ranks_an_ab_test_audience_into_arms_after_the_cap(self, _dispatch, mode, cap, last_phase, expected):
        person_ids = [f"0197{index:04d}-0000-0000-0000-000000000000" for index in range(21)]
        job = self._job(
            audience_status=HogFlowBatchJobAudienceStatus.RESOLVING,
            ab_test={"mode": mode, "flag_key": "broadcast-ab-1"},
        )

        with patch(QUERY, return_value=person_ids):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=cap
            )

        sent = {**self._arms(job, ["control", "test"]), **self._arms(job, ["held"])}
        assert {arm: list(sent.values()).count(arm) for arm in expected} == expected
        assert list(self._arms(job, last_phase))[-1] == person_ids[cap]

    def test_stores_copied_members_in_chunks_and_ranks_them_once_done(self, _dispatch):
        job = self._job(ab_test={"mode": "split", "flag_key": "broadcast-ab-1"})
        stale = HogFlowBatchJob.objects.get(pk=job.pk)

        first = request_audience_snapshot(
            team_id=self.team.pk,
            batch_job_id=str(job.id),
            dedupe_key=None,
            max_audience_size=100,
            members=SnapshotMembers(person_ids=PERSON_IDS[:4], offset=0, done=False),
        )
        done = request_audience_snapshot(
            team_id=self.team.pk,
            batch_job_id=str(job.id),
            dedupe_key=None,
            max_audience_size=100,
            members=SnapshotMembers(person_ids=PERSON_IDS[4:], offset=4, done=True),
        )

        # A copy that read the audience before it was ready waits on the lock, and must leave it alone.
        _store_copied_members(stale, SnapshotMembers(person_ids=PERSON_IDS[:1], offset=0, done=True), 100)

        assert (first.status, done.status, done.audience_size) == ("resolving", "ready", 7)
        assert sorted(self._arms(job, ["control", "test"]).values()) == ["control"] * 4 + ["test"] * 3

    def test_ending_the_run_drops_its_stored_audience(self, _dispatch):
        job = self._job(audience_status=HogFlowBatchJobAudienceStatus.RESOLVING)
        with patch(QUERY, return_value=PERSON_IDS):
            resolve_audience_snapshot(
                team_id=self.team.pk, batch_job_id=str(job.id), dedupe_key=None, max_audience_size=100
            )
        assert self._members(job)

        with patch(DELETE_TASK) as mock_delete, self.captureOnCommitCallbacks(execute=True):
            set_batch_job_status(team_id=self.team.pk, batch_job_id=job.id, status=HogFlowBatchJobState.COMPLETED)

        mock_delete.assert_called_once_with(self.team.pk, str(job.id))
