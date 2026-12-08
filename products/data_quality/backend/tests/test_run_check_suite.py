from contextlib import nullcontext
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from parameterized import parameterized
from temporalio import workflow as temporal_workflow

from posthog.hogql.database.database import Database
from posthog.hogql.errors import UNRESOLVED_FIELD_MESSAGE, QueryError

from posthog.models.user import User

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.facade.enums import (
    CheckRunStatus,
    CheckSeverity,
    CheckType,
    SubjectType,
    SuiteRunStatus,
    SuiteRunTrigger,
)
from products.data_quality.backend.logic.runner import SUBJECT_NAME_TAKEN
from products.data_quality.backend.models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from products.data_quality.backend.temporal.activities.finalize_check_suite import _finalize
from products.data_quality.backend.temporal.activities.notify_failing_checks import _notify_failing_checks
from products.data_quality.backend.temporal.activities.prepare_check_suite import _prepare
from products.data_quality.backend.temporal.activities.run_check_batch import _run_batch
from products.data_quality.backend.temporal.contracts import (
    BatchOutcome,
    CheckSuiteResult,
    FinalizeCheckSuiteInputs,
    NotifyFailingChecksInputs,
    PreparedSuite,
    RunCheckBatchInputs,
    RunCheckSuiteInputs,
)
from products.data_quality.backend.temporal.workflows.run_check_suite import RunCheckSuiteWorkflow
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

RUNNER_QUERY = "products.data_quality.backend.logic.runner.execute_hogql_query"
ACTIVITY_INFO = "products.data_quality.backend.temporal.activities.prepare_check_suite.activity.info"
NOTIFY_ONE_CHECK = (
    "products.data_quality.backend.temporal.activities.notify_failing_checks.notify_check_started_failing"
)


class _Response:
    def __init__(self, columns: list[str], row: list) -> None:
        self.columns = columns
        self.results = [row]


class _ActivityInfo:
    workflow_id = "wf-1"
    workflow_run_id = "run-1"


class TestCheckSuiteActivities(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )

    def _check(self, **kwargs) -> DataQualityCheck:
        defaults = {
            "team": self.team,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": self.view.id,
            "subject_name": "orders",
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            "fingerprint": uuid4().hex,
            "created_by": self.user,
        }
        return DataQualityCheck.objects.for_team(self.team.id).create(**{**defaults, **kwargs})

    def _prepare(self, **kwargs) -> PreparedSuite:
        schedule_enabled = kwargs.pop("schedule_enabled", True)
        trigger = kwargs.pop("trigger", SuiteRunTrigger.MANUAL)
        if trigger == SuiteRunTrigger.MANUAL:
            kwargs.setdefault("created_by_id", self.user.id)
        inputs = RunCheckSuiteInputs(
            team_id=self.team.id,
            trigger=trigger,
            saved_query_ids=kwargs.pop("saved_query_ids", [str(self.view.id)]),
            **kwargs,
        )
        with patch(ACTIVITY_INFO, return_value=_ActivityInfo()):
            return _prepare(inputs, schedule_enabled=schedule_enabled)

    def test_a_subject_with_no_checks_produces_no_batches(self) -> None:
        prepared = self._prepare()

        assert prepared.batches == []
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        assert suite_run.subject_uuid == self.view.id

    def test_a_suite_spanning_several_subjects_records_none_of_them(self) -> None:
        other_view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="refunds", query={"kind": "HogQLQuery"}
        )

        prepared = self._prepare(saved_query_ids=[str(self.view.id), str(other_view.id)])

        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        assert suite_run.subject_uuid is None
        assert suite_run.subject_type == ""

    def test_disabled_and_deleted_checks_are_not_selected(self) -> None:
        runnable = self._check()
        self._check(enabled=False)
        self._check(deleted=True)

        prepared = self._prepare()

        assert prepared.batches == [[str(runnable.id)]]

    def test_table_checks_are_selected_by_table_ids(self) -> None:
        table_id = uuid4()
        on_table = self._check(saved_query_id=None, table_id=table_id, subject_type=SubjectType.TABLE)
        self._check()

        prepared = self._prepare(saved_query_ids=[], table_ids=[str(table_id)], trigger=SuiteRunTrigger.SOURCE_SYNC)

        assert prepared.batches == [[str(on_table.id)]]
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        assert suite_run.subject_type == SubjectType.TABLE
        assert suite_run.subject_uuid == table_id

    def test_scheduled_metric_suite_selects_checks_and_reuses_history_on_retry(self) -> None:
        metric_id = uuid4()
        on_metric = self._check(saved_query_id=None, metric_id=metric_id, subject_type=SubjectType.METRIC)
        self._check()

        prepared = self._prepare(
            saved_query_ids=[],
            metric_ids=[str(metric_id)],
            trigger=SuiteRunTrigger.SCHEDULED,
        )
        assert prepared.batches == [[str(on_metric.id)]]
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        assert suite.subject_type == SubjectType.METRIC
        assert suite.subject_uuid == metric_id
        retried = self._prepare(
            saved_query_ids=[],
            metric_ids=[str(metric_id)],
            trigger=SuiteRunTrigger.SCHEDULED,
        )
        assert retried.suite_run_id == prepared.suite_run_id

    def test_mixed_metric_and_view_suite_has_no_single_subject(self) -> None:
        prepared = self._prepare(metric_ids=[str(uuid4())])
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        assert suite.subject_uuid is None

    def test_a_paused_schedule_prepares_no_batches(self) -> None:
        metric_id = uuid4()
        self._check(saved_query_id=None, metric_id=metric_id, subject_type=SubjectType.METRIC)

        prepared = self._prepare(
            saved_query_ids=[],
            schedule_enabled=False,
            metric_ids=[str(metric_id)],
            trigger=SuiteRunTrigger.SCHEDULED,
        )

        assert prepared.batches == []

    def test_a_batch_counts_each_outcome_and_records_a_run_per_check(self) -> None:
        passing = self._check()
        failing = self._check(column_name="total")
        erroring = self._check(check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "nonsense ((("})
        prepared = self._prepare()

        def _fake_query(query, team, query_type, **kwargs):
            failure_count = 4 if "total" in str(query.to_hogql()) else 0
            return _Response(["failure_count", "observed_value"], [failure_count, failure_count])

        with patch(RUNNER_QUERY, side_effect=_fake_query):
            outcome = _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(passing.id), str(failing.id), str(erroring.id)],
                )
            )

        assert (outcome.passed, outcome.failed, outcome.errored) == (1, 1, 1)
        assert outcome.failed_blocking == 1
        runs = DataQualityCheckRun.objects.for_team(self.team.id).filter(suite_run_id=prepared.suite_run_id)
        assert runs.count() == 3
        assert runs.get(quality_check=erroring).status == CheckRunStatus.ERRORED

    def test_a_check_disabled_after_prepare_is_not_run(self) -> None:
        stays = self._check()
        disabled_later = self._check(column_name="total")
        prepared = self._prepare()

        DataQualityCheck.objects.for_team(self.team.id).filter(id=disabled_later.id).update(enabled=False)

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])):
            outcome = _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(stays.id), str(disabled_later.id)],
                )
            )

        assert outcome.passed == 1
        runs = DataQualityCheckRun.objects.for_team(self.team.id).filter(suite_run_id=prepared.suite_run_id)
        assert list(runs.values_list("quality_check_id", flat=True)) == [stays.id]

    @parameterized.expand([("one_author", False), ("two_authors", True)])
    def test_checks_that_run_as_the_same_user_share_one_database(self, _name: str, second_author: bool) -> None:
        other = User.objects.create_and_join(self.organization, "other@posthog.com", None)
        first = self._check(
            check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "select 1"}, created_by=self.user
        )
        second = self._check(
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "select 2"},
            created_by=other if second_author else self.user,
        )
        prepared = self._prepare(trigger=SuiteRunTrigger.MATERIALIZATION)
        build_database = Database.create_for
        built_for: dict[int, object] = {}

        def _build(*args, **kwargs):
            database = build_database(*args, **kwargs)
            built_for[id(database)] = kwargs.get("user")
            return database

        with (
            patch.object(Database, "create_for", side_effect=_build),
            patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query,
        ):
            _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(first.id), str(second.id)],
                )
            )

        databases = [call.kwargs["context"].database for call in query.call_args_list]
        assert [built_for[id(database)] for database in databases] == [
            call.kwargs["user"] for call in query.call_args_list
        ]
        assert len({id(database) for database in databases}) == (2 if second_author else 1)

    def test_a_check_that_finds_the_shared_database_stale_reruns_on_a_fresh_one(self) -> None:
        first = self._check()
        second = self._check(column_name="total")
        prepared = self._prepare(trigger=SuiteRunTrigger.MATERIALIZATION)
        databases: list[object] = []

        def _query(*, context, **kwargs):
            if databases and context.database is databases[0]:
                raise QueryError(f"{UNRESOLVED_FIELD_MESSAGE}: total")
            databases.append(context.database)
            return _Response(["failure_count", "observed_value"], [0, 0])

        with patch(RUNNER_QUERY, side_effect=_query):
            outcome = _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(first.id), str(second.id)],
                )
            )

        assert (outcome.passed, outcome.errored) == (2, 0)

    def _materialize(self, view: DataWarehouseSavedQuery) -> None:
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="_key", access_secret="_secret")
        view.table = DataWarehouseTable.objects.create(
            name=view.name,
            team=self.team,
            columns={"customer_id": "String"},
            credential=credential,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern=f"http://localhost:19000/bucket/team_1_model_x/modeling/{view.name}",
            queryable_folder="query_1000000000000",
        )
        view.save()

    def _sync_a_table_named(self, name: str) -> None:
        DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://bucket/synced_{name}",
            columns={"customer_id": "String"},
        )

    def _run_staged_batch(self, suite_run_id: str, check: DataQualityCheck, view: DataWarehouseSavedQuery):
        with patch(RUNNER_QUERY) as query:
            outcome = _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=suite_run_id,
                    check_ids=[str(check.id)],
                    staged_queryable_folder="query_2000000000000",
                    staged_saved_query_id=str(view.id),
                )
            )
        query.assert_not_called()
        return outcome

    @parameterized.expand(
        [
            ("error", CheckSeverity.ERROR, True, 1),
            ("warn", CheckSeverity.WARN, True, 0),
            ("error_without_author", CheckSeverity.ERROR, False, 1),
        ]
    )
    def test_a_staged_check_whose_subject_name_is_taken_holds_the_publish_by_severity(
        self, _name: str, severity: CheckSeverity, authored: bool, failed_blocking: int
    ) -> None:
        self._materialize(self.view)
        self._sync_a_table_named("orders")
        check = self._check(severity=severity, created_by=self.user if authored else None)
        prepared = self._prepare(trigger=SuiteRunTrigger.MANUAL if authored else SuiteRunTrigger.MATERIALIZATION)

        outcome = self._run_staged_batch(prepared.suite_run_id, check, self.view)

        assert (outcome.errored, outcome.failed_blocking) == (1, failed_blocking)
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).error == SUBJECT_NAME_TAKEN

    def test_a_staged_batch_whose_view_name_reaches_a_non_s3_table_holds_the_publish(self) -> None:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="events", query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )
        self._materialize(view)
        check = self._check(saved_query_id=view.id, subject_name="events")
        prepared = self._prepare(saved_query_ids=[str(view.id)])

        outcome = self._run_staged_batch(prepared.suite_run_id, check, view)

        assert (outcome.errored, outcome.failed_blocking) == (1, 1)
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).error == SUBJECT_NAME_TAKEN

    def test_a_service_retry_that_finds_the_subject_name_taken_reports_the_taken_name(self) -> None:
        self._materialize(self.view)
        first = self._check()
        second = self._check()
        prepared = self._prepare(trigger=SuiteRunTrigger.MATERIALIZATION)
        queries: list[bool] = []

        def _query(**kwargs):
            queries.append(kwargs["bypass_warehouse_access_control"])
            if len(queries) == 2:
                self._sync_a_table_named("orders")
                raise QueryError(f"{UNRESOLVED_FIELD_MESSAGE}: customer_id")
            return _Response(["failure_count", "observed_value"], [0, 0])

        with patch(RUNNER_QUERY, side_effect=_query):
            _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(first.id), str(second.id)],
                )
            )

        assert queries == [True, True]
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=second).error == SUBJECT_NAME_TAKEN

    def test_a_staged_audit_that_cannot_reach_the_staged_files_runs_no_check(self) -> None:
        check = self._check()
        prepared = self._prepare()

        with patch(RUNNER_QUERY) as query:
            outcome = _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=prepared.suite_run_id,
                    check_ids=[str(check.id)],
                    staged_queryable_folder="query_2000000000000",
                    staged_saved_query_id=str(self.view.id),
                )
            )

        query.assert_not_called()
        assert (outcome.errored, outcome.failed_blocking) == (1, 0)
        run = DataQualityCheckRun.objects.for_team(self.team.id).get(suite_run_id=prepared.suite_run_id)
        assert run.status == CheckRunStatus.ERRORED
        assert "staged files" in run.error
        assert run.audited_staged_refresh

    def _fail_checks(self, checks: list[DataQualityCheck]) -> str:
        suite_run_id = self._prepare(created_by_id=self.user.id).suite_run_id
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [4, 4])):
            _run_batch(
                RunCheckBatchInputs(
                    team_id=self.team.id,
                    suite_run_id=suite_run_id,
                    check_ids=[str(check.id) for check in checks],
                )
            )
        return suite_run_id

    def _notify(self, suite_run_id: str) -> MagicMock:
        with patch(NOTIFY_ONE_CHECK, return_value=1) as notify:
            _notify_failing_checks(NotifyFailingChecksInputs(team_id=self.team.id, suite_run_id=suite_run_id))
        return notify

    @parameterized.expand(
        [
            ("error_severity_first_failure", CheckSeverity.ERROR, None, "", True),
            ("warn_severity", CheckSeverity.WARN, None, "", False),
            ("a_streak_opened_before_this_run", CheckSeverity.ERROR, timedelta(minutes=-5), "", False),
            ("a_streak_reopened_after_this_run", CheckSeverity.ERROR, timedelta(milliseconds=1), "", False),
            ("an_overlapping_run_errored_after_this_one", CheckSeverity.ERROR, None, CheckRunStatus.ERRORED, True),
            ("the_check_has_since_passed", CheckSeverity.ERROR, None, CheckRunStatus.PASSED, False),
        ]
    )
    def test_only_the_checks_this_suite_moved_into_failing_are_notified(
        self, _name: str, severity: CheckSeverity, streak_shift: timedelta | None, newest_status: str, expected: bool
    ) -> None:
        check = self._check(severity=severity)
        suite_run_id = self._fail_checks([check])
        if newest_status:
            updates: dict = {"last_status": newest_status}
            if newest_status == CheckRunStatus.PASSED:
                updates["failing_since"] = None
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(**updates)
        if streak_shift is not None:
            run = DataQualityCheckRun.objects.for_team(self.team.id).get(suite_run_id=suite_run_id)
            assert run.finished_at is not None
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(
                failing_since=run.finished_at + streak_shift
            )

        notify = self._notify(suite_run_id)

        assert notify.call_count == (1 if expected else 0)

    @parameterized.expand(
        [("lowered_to_warn", CheckSeverity.WARN, True), ("raised_to_error", CheckSeverity.ERROR, False)]
    )
    def test_a_severity_edit_after_the_batch_does_not_change_what_the_suite_reports(
        self, _name: str, edited_to: CheckSeverity, expected: bool
    ) -> None:
        check = self._check(severity=CheckSeverity.ERROR if expected else CheckSeverity.WARN)
        suite_run_id = self._fail_checks([check])
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(severity=edited_to)

        notify = self._notify(suite_run_id)

        assert notify.call_count == (1 if expected else 0)

    def test_the_idempotency_key_names_the_check_and_the_streak_it_opened(self) -> None:
        check = self._check()
        suite_run_id = self._fail_checks([check])

        notify = self._notify(suite_run_id)

        check.refresh_from_db()
        assert check.failing_since is not None
        assert notify.call_args.kwargs["idempotency_key"] == (
            f"check-failing-{check.id}-{check.failing_since.isoformat()}"
        )

    @parameterized.expand([("pinned", False), ("unpinnable", True)])
    def test_the_references_the_run_pinned_are_handed_to_the_notice(self, _name: str, unpinnable: bool) -> None:
        check = self._check(check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "SELECT 1 FROM orders"})
        pinning = (
            patch("products.data_quality.backend.logic.runner.pin_referenced_subjects", return_value=None)
            if unpinnable
            else nullcontext()
        )
        with pinning:
            suite_run_id = self._fail_checks([check])

        notify = self._notify(suite_run_id)

        expected = None if unpinnable else [{"subject_type": SubjectType.VIEW, "subject_uuid": str(self.view.id)}]
        assert notify.call_args.kwargs["executed_references"] == expected

    def test_the_checks_of_one_activity_share_one_access_lookup_per_member(self) -> None:
        first = self._check()
        second = self._check(column_name="total")
        suite_run_id = self._fail_checks([first, second])

        notify = self._notify(suite_run_id)

        caches = [call.kwargs["access_cache"] for call in notify.call_args_list]
        assert len(caches) == 2
        assert caches[0] is caches[1]

    def test_a_check_hard_deleted_after_its_batch_leaves_the_others_notified(self) -> None:
        deleted = self._check()
        survivor = self._check(column_name="total")
        suite_run_id = self._fail_checks([deleted, survivor])
        DataQualityCheck.objects.for_team(self.team.id).filter(id=deleted.id).delete()

        notify = self._notify(suite_run_id)

        assert [call.args[0].id for call in notify.call_args_list] == [survivor.id]

    def test_finalize_sums_batch_outcomes_into_the_report(self) -> None:
        prepared = self._prepare()

        result = _finalize(
            FinalizeCheckSuiteInputs(
                team_id=self.team.id,
                suite_run_id=prepared.suite_run_id,
                outcomes=[BatchOutcome(passed=2, failed=1, failed_blocking=1), BatchOutcome(passed=3, errored=1)],
            )
        )

        assert (result.checks_passed, result.checks_failed, result.checks_errored) == (5, 1, 1)
        assert result.checks_failed_blocking == 1
        assert result.status == SuiteRunStatus.COMPLETED

    def test_finalize_retry_preserves_counters_adjusted_after_completion(self) -> None:
        prepared = self._prepare()
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=prepared.suite_run_id)
        suite_run.status = SuiteRunStatus.COMPLETED
        suite_run.checks_failed = 1
        suite_run.save(update_fields=["status", "checks_failed", "updated_at"])

        result = _finalize(
            FinalizeCheckSuiteInputs(
                team_id=self.team.id,
                suite_run_id=prepared.suite_run_id,
                outcomes=[BatchOutcome(failed=2, failed_blocking=2)],
            )
        )

        suite_run.refresh_from_db()
        assert result.checks_failed == 1
        assert suite_run.checks_failed == 1


class TestRunCheckSuiteWorkflow(BaseTest):
    def _run(self, prepared: PreparedSuite, activity_results: list) -> tuple[CheckSuiteResult, AsyncMock]:
        execute_activity = AsyncMock(side_effect=[prepared, *activity_results])
        # workflow.logger only resolves inside a real workflow event loop, and these drive the
        # coroutine directly.
        with (
            patch.object(temporal_workflow, "execute_activity", new=execute_activity),
            patch.object(temporal_workflow, "logger"),
        ):
            result = async_to_sync(RunCheckSuiteWorkflow().run)(
                RunCheckSuiteInputs(team_id=self.team.id, trigger=SuiteRunTrigger.MANUAL)
            )
        return result, execute_activity

    def test_an_empty_suite_skips_the_batch_activities(self) -> None:
        empty = CheckSuiteResult(suite_run_id="s-1", status=SuiteRunStatus.EMPTY)

        result, execute_activity = self._run(PreparedSuite(suite_run_id="s-1", batches=[]), [empty])

        assert result.status == SuiteRunStatus.EMPTY
        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert started == ["prepare_check_suite_activity", "mark_check_suite_empty_activity"]

    def test_every_batch_is_run_and_folded_into_finalize(self) -> None:
        prepared = PreparedSuite(suite_run_id="s-1", batches=[["a"], ["b"]])
        completed = CheckSuiteResult(suite_run_id="s-1", status=SuiteRunStatus.COMPLETED, checks_failed=1)

        result, execute_activity = self._run(
            prepared, [BatchOutcome(passed=1), BatchOutcome(failed=1), completed, None]
        )

        assert result.status == SuiteRunStatus.COMPLETED
        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert started == [
            "prepare_check_suite_activity",
            "run_check_batch_activity",
            "run_check_batch_activity",
            "finalize_check_suite_activity",
            "notify_failing_checks_activity",
        ]
        finalize_inputs = execute_activity.await_args_list[-2].args[1]
        assert [outcome.passed for outcome in finalize_inputs.outcomes] == [1, 0]
        assert execute_activity.await_args_list[-1].args[1].suite_run_id == "s-1"

    def test_a_suite_with_nothing_failing_does_not_notify(self) -> None:
        prepared = PreparedSuite(suite_run_id="s-1", batches=[["a"]])
        completed = CheckSuiteResult(suite_run_id="s-1", status=SuiteRunStatus.COMPLETED, checks_errored=1)

        result, execute_activity = self._run(prepared, [BatchOutcome(errored=1), completed])

        assert result.status == SuiteRunStatus.COMPLETED
        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert "notify_failing_checks_activity" not in started

    def test_a_notify_failure_leaves_the_suite_completed(self) -> None:
        prepared = PreparedSuite(suite_run_id="s-1", batches=[["a"]])
        completed = CheckSuiteResult(suite_run_id="s-1", status=SuiteRunStatus.COMPLETED, checks_failed=1)

        result, execute_activity = self._run(
            prepared, [BatchOutcome(failed=1), completed, RuntimeError("the notifications backend is down")]
        )

        assert result.status == SuiteRunStatus.COMPLETED
        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert "mark_check_suite_failed_activity" not in started

    def test_a_failed_batch_marks_the_prepared_suite_failed_and_reraises(self) -> None:
        prepared = PreparedSuite(suite_run_id="s-1", batches=[["a"]])
        boom = RuntimeError("batch exhausted its retries")
        execute_activity = AsyncMock(side_effect=[prepared, boom, None])

        with patch.object(temporal_workflow, "execute_activity", new=execute_activity):
            with self.assertRaises(RuntimeError):
                async_to_sync(RunCheckSuiteWorkflow().run)(
                    RunCheckSuiteInputs(team_id=self.team.id, trigger=SuiteRunTrigger.MANUAL)
                )

        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert started == [
            "prepare_check_suite_activity",
            "run_check_batch_activity",
            "mark_check_suite_failed_activity",
        ]
        assert execute_activity.await_args_list[-1].args[1].suite_run_id == "s-1"

    @parameterized.expand(
        [
            ("with_a_precreated_row", "pre-1", ["prepare_check_suite_activity", "mark_check_suite_failed_activity"]),
            ("without_a_row", None, ["prepare_check_suite_activity"]),
        ]
    )
    def test_a_prepare_failure_marks_only_a_precreated_row(self, _name, suite_run_id, expected_activities) -> None:
        execute_activity = AsyncMock(side_effect=[RuntimeError("prepare exhausted its retries"), None])

        with patch.object(temporal_workflow, "execute_activity", new=execute_activity):
            with self.assertRaises(RuntimeError):
                async_to_sync(RunCheckSuiteWorkflow().run)(
                    RunCheckSuiteInputs(team_id=self.team.id, trigger=SuiteRunTrigger.MANUAL, suite_run_id=suite_run_id)
                )

        started = [call.args[0].__name__ for call in execute_activity.await_args_list]
        assert started == expected_activities
        if suite_run_id is not None:
            assert execute_activity.await_args_list[-1].args[1].suite_run_id == suite_run_id
