import uuid
import random
import asyncio
import datetime as dt
import dataclasses
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import pytest
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.utils import timezone

from asgiref.sync import sync_to_async
from parameterized import parameterized
from prometheus_client import CollectorRegistry
from temporalio.client import ScheduleOverlapPolicy, WorkflowExecutionStatus
from temporalio.common import SearchAttributePair, TypedSearchAttributes
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team
from posthog.temporal.common.search_attributes import POSTHOG_SCHEDULE_FINGERPRINT_KEY

from products.replay_vision.backend.enqueue_claims import try_claim_enqueue_slot
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerOrigin, ScannerType
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.temporal.activities.backfill import reap_backfill_schedules_activity
from products.replay_vision.backend.temporal.activities.complete_observation_requests import (
    complete_observation_requests_activity,
)
from products.replay_vision.backend.temporal.activities.reap_childless_inline_scanners import (
    reap_childless_inline_scanners_activity,
)
from products.replay_vision.backend.temporal.activities.reap_orphaned_observations import (
    reap_orphaned_observations_activity,
)
from products.replay_vision.backend.temporal.activities.reconciler_activities import (
    _list_enabled_scanners,
    _list_scanner_schedules,
    delete_scanner_schedule_activity,
    plan_scanner_schedule_ops,
    plan_scanner_schedule_ops_activity,
    upsert_scanner_schedule_activity,
)
from products.replay_vision.backend.temporal.activities.start_launched_scanners import start_launched_scanners_activity
from products.replay_vision.backend.temporal.constants import (
    INLINE_SCANNER_REAP_GRACE,
    OBSERVATION_ORPHAN_CUTOFF,
    RECONCILER_EXECUTION_TIMEOUT,
    RECONCILER_INTERVAL,
    RECONCILER_SCHEDULE_ID,
    RECONCILER_WORKFLOW_ID,
    RECONCILER_WORKFLOW_NAME,
    SCANNER_SCHEDULE_ID_PREFIX,
    SWEEP_SCANNER_WORKFLOW_NAME,
)
from products.replay_vision.backend.temporal.reconciler import (
    RECONCILE_CONCURRENT_REAPERS_PATCH,
    ReconcileScannerSchedulesWorkflow,
    create_replay_vision_reconciler_schedule,
)
from products.replay_vision.backend.temporal.reconciler_types import (
    EnabledScannerEntry,
    ReconcileScannerSchedulesInputs,
    ScannerScheduleEntry,
)
from products.replay_vision.backend.temporal.schedule import (
    compute_schedule_fingerprint,
    load_enabled_scanner_schedule_states,
)
from products.replay_vision.backend.tests.helpers import create_experiment, make_scanner


def _live_activity_env() -> ActivityEnvironment:
    env = ActivityEnvironment()
    # The default start is the epoch, which would put every query budget measured from it in the past.
    env.info = dataclasses.replace(env.info, started_time=dt.datetime.now(dt.UTC))
    return env


@pytest.fixture
def org_team(db) -> tuple[Organization, Team]:
    org = Organization.objects.create(name="vision-reconciler-test-org")
    team = Team.objects.create(organization=org, name="vision-reconciler-test-team")
    return org, team


@pytest.mark.django_db(transaction=True)
def test_a_scanner_without_sweep_state_does_not_stop_the_reconciler(org_team) -> None:
    # The reconciler lists every team's scanners in one pass, so one broken row must not cost the rest their schedules.
    _, team = org_team
    healthy = make_scanner(team)
    broken = make_scanner(team, name="no sweep state")
    ReplayScannerSweepState.objects.for_team(team.id).filter(pk=broken.pk).delete()

    assert set(load_enabled_scanner_schedule_states().keys()) == {healthy.id, broken.id}


@pytest.mark.django_db(transaction=True)
def test_load_enabled_scanner_schedule_states_includes_only_scanners_that_should_sweep(org_team) -> None:
    _, team = org_team
    now = dt.datetime.now(dt.UTC)
    enabled = make_scanner(team)
    make_scanner(team, name="disabled", enabled=False)
    pause_over = make_scanner(team, name="pause-over")
    paused = make_scanner(team, name="paused")
    ReplayScannerSweepState.objects.unscoped().filter(pk=pause_over.pk).update(
        sweep_paused_until=now - dt.timedelta(minutes=1)
    )
    ReplayScannerSweepState.objects.unscoped().filter(pk=paused.pk).update(
        sweep_paused_until=now + dt.timedelta(hours=1)
    )

    assert set(load_enabled_scanner_schedule_states().keys()) == {enabled.id, pause_over.id}
    assert load_enabled_scanner_schedule_states()[enabled.id].team_id == team.id

    paused.refresh_from_db()
    paused.save(update_fields=["name"])
    assert paused.id in load_enabled_scanner_schedule_states()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["config", "cadence"])
def test_load_enabled_scanner_schedule_states_fingerprint_changes_with_config_and_cadence(
    org_team, change: str
) -> None:
    _, team = org_team
    scanner = make_scanner(team, scanner_config={"prompt": "a"})
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=7)
    ReplayScanner.objects.filter(pk=scanner.pk).update(created_at=long_ago, updated_at=long_ago)
    before = load_enabled_scanner_schedule_states()[scanner.id]
    if change == "config":
        scanner.scanner_config = {"prompt": "b"}
        scanner.save(update_fields=["scanner_config"])
    else:
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            last_found_candidates_at=dt.datetime.now(dt.UTC)
        )
    after = load_enabled_scanner_schedule_states()[scanner.id]
    assert before.fingerprint != after.fingerprint
    if change == "cadence":
        assert (before.interval, after.interval) == (dt.timedelta(minutes=60), dt.timedelta(minutes=5))


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_list_enabled_scanners_returns_enabled_only(org_team) -> None:
    _, team = org_team
    enabled = await sync_to_async(make_scanner)(team)
    await sync_to_async(make_scanner)(team, name="disabled", enabled=False)
    entries = await _list_enabled_scanners()
    assert {e.scanner_id for e in entries} == {enabled.id}
    [entry] = entries
    assert entry.team_id == team.id
    assert entry.fingerprint


def _fake_listing(*, schedule_id: str, workflow_name: str, fingerprint: str | None) -> Any:
    listing = type("ScheduleListing", (), {})()
    listing.id = schedule_id
    action = type("Action", (), {"workflow": workflow_name})()
    listing.schedule = type("Schedule", (), {"action": action})()
    pairs = (
        [SearchAttributePair(key=POSTHOG_SCHEDULE_FINGERPRINT_KEY, value=fingerprint)]
        if fingerprint is not None
        else []
    )
    listing.typed_search_attributes = TypedSearchAttributes(search_attributes=pairs)
    return listing


async def _async_iter(items: list[Any]):
    for item in items:
        yield item


async def _run_list_schedules(listings: list[Any]) -> list[Any]:
    client = AsyncMock()
    client.list_schedules = AsyncMock(return_value=_async_iter(listings))
    with patch(
        "products.replay_vision.backend.temporal.activities.reconciler_activities.async_connect",
        AsyncMock(return_value=client),
    ):
        return await _list_scanner_schedules()


_PARSEABLE_SCANNER_ID = uuid.uuid4()


def _listing_cases() -> list[tuple[str, list[Any], list[tuple[uuid.UUID, str | None]]]]:
    return [
        (
            "parses_stamped_listing",
            [
                _fake_listing(
                    schedule_id=f"{SCANNER_SCHEDULE_ID_PREFIX}-{_PARSEABLE_SCANNER_ID}",
                    workflow_name=SWEEP_SCANNER_WORKFLOW_NAME,
                    fingerprint="abc",
                )
            ],
            [(_PARSEABLE_SCANNER_ID, "abc")],
        ),
        (
            "treats_untagged_legacy_as_none",
            [
                _fake_listing(
                    schedule_id=f"{SCANNER_SCHEDULE_ID_PREFIX}-{_PARSEABLE_SCANNER_ID}",
                    workflow_name=SWEEP_SCANNER_WORKFLOW_NAME,
                    fingerprint=None,
                )
            ],
            [(_PARSEABLE_SCANNER_ID, None)],
        ),
        (
            "skips_wrong_prefix_workflow_and_uuid",
            [
                _fake_listing(
                    schedule_id="some-other-prefix-foo",
                    workflow_name=SWEEP_SCANNER_WORKFLOW_NAME,
                    fingerprint="x",
                ),
                _fake_listing(
                    schedule_id=f"{SCANNER_SCHEDULE_ID_PREFIX}-{uuid.uuid4()}",
                    workflow_name="some-other-workflow",
                    fingerprint="x",
                ),
                _fake_listing(
                    schedule_id=f"{SCANNER_SCHEDULE_ID_PREFIX}-not-a-uuid",
                    workflow_name=SWEEP_SCANNER_WORKFLOW_NAME,
                    fingerprint="x",
                ),
            ],
            [],
        ),
    ]


@pytest.mark.asyncio
@parameterized.expand(_listing_cases())
async def test_list_scanner_schedules_activity(
    _name: str, listings: list[Any], expected: list[tuple[uuid.UUID, str | None]]
) -> None:
    entries = await _run_list_schedules(listings)
    assert [(e.scanner_id, e.fingerprint) for e in entries] == expected


class _ReconcileMocks:
    def __init__(
        self,
        *,
        enabled: list[EnabledScannerEntry],
        existing: list[ScannerScheduleEntry],
        upsert_errors_for_ids: set[uuid.UUID] | None = None,
        delete_errors_for_ids: set[uuid.UUID] | None = None,
        reap_error: Exception | None = None,
        plan_error: Exception | None = None,
        plan_gate: asyncio.Event | None = None,
    ) -> None:
        self.enabled = enabled
        self.existing = existing
        self.upsert_errors = upsert_errors_for_ids or set()
        self.delete_errors = delete_errors_for_ids or set()
        self.reap_error = reap_error
        self.plan_error = plan_error
        self.plan_gate = plan_gate
        self.reap_calls = 0
        self.upserted: list[uuid.UUID] = []
        self.deleted: list[uuid.UUID] = []
        self.calls: list[Any] = []

    async def execute_activity(self, activity_fn: Any, activity_input: Any = None, **_: Any) -> Any:
        self.calls.append(activity_fn)
        if activity_fn in (
            reap_childless_inline_scanners_activity,
            reap_backfill_schedules_activity,
            start_launched_scanners_activity,
            complete_observation_requests_activity,
        ):
            return 0
        if activity_fn is reap_orphaned_observations_activity:
            self.reap_calls += 1
            if self.plan_gate:
                self.plan_gate.set()
            if self.reap_error:
                raise self.reap_error
            return 0
        if activity_fn is plan_scanner_schedule_ops_activity:
            if self.plan_gate:
                await self.plan_gate.wait()
            if self.plan_error:
                raise self.plan_error
            return plan_scanner_schedule_ops(self.enabled, self.existing)
        if activity_fn is upsert_scanner_schedule_activity:
            if activity_input.scanner_id in self.upsert_errors:
                raise RuntimeError(f"upsert boom for {activity_input.scanner_id}")
            self.upserted.append(activity_input.scanner_id)
            return None
        if activity_fn is delete_scanner_schedule_activity:
            if activity_input.scanner_id in self.delete_errors:
                raise RuntimeError(f"delete boom for {activity_input.scanner_id}")
            self.deleted.append(activity_input.scanner_id)
            return None
        raise AssertionError(f"unexpected activity: {activity_fn!r}")


async def _run_reconcile(mocks: _ReconcileMocks, *, concurrent_reapers: bool = True):
    # `workflow.logger` reaches into the workflow runtime, which isn't set up here.
    fake_logger = type(
        "Logger",
        (),
        {"warning": staticmethod(lambda *_a, **_kw: None), "exception": staticmethod(lambda *_a, **_kw: None)},
    )()
    with (
        patch("temporalio.workflow.execute_activity", side_effect=mocks.execute_activity),
        patch("temporalio.workflow.logger", fake_logger),
        patch(
            "temporalio.workflow.patched",
            side_effect=lambda patch_id: concurrent_reapers or patch_id != RECONCILE_CONCURRENT_REAPERS_PATCH,
        ),
        patch("temporalio.workflow.deprecate_patch"),
    ):
        return await ReconcileScannerSchedulesWorkflow().run(ReconcileScannerSchedulesInputs())


def _enabled(*entries: tuple[uuid.UUID, int, str]) -> list[EnabledScannerEntry]:
    return [EnabledScannerEntry(scanner_id=sid, team_id=tid, fingerprint=fp) for sid, tid, fp in entries]


def _existing(*entries: tuple[uuid.UUID, str | None]) -> list[ScannerScheduleEntry]:
    return [ScannerScheduleEntry(scanner_id=sid, fingerprint=fp) for sid, fp in entries]


def _new_and_orphan() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_new, sid_in_sync, sid_orphan = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fp = compute_schedule_fingerprint({"sample_rate": 0.5})
    return (
        _ReconcileMocks(
            enabled=_enabled((sid_new, 1, fp), (sid_in_sync, 2, fp)),
            existing=_existing((sid_in_sync, fp), (sid_orphan, fp)),
        ),
        {"upserted": [sid_new], "deleted": [sid_orphan]},
    )


def _in_sync() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_a, sid_b = uuid.uuid4(), uuid.uuid4()
    fp = compute_schedule_fingerprint({"sample_rate": 0.1})
    return (
        _ReconcileMocks(
            enabled=_enabled((sid_a, 1, fp), (sid_b, 2, fp)),
            existing=_existing((sid_a, fp), (sid_b, fp)),
        ),
        {"upserted": [], "deleted": []},
    )


def _drift_and_legacy() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_legacy, sid_stale, sid_clean, sid_new = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    current_fp = compute_schedule_fingerprint({"sample_rate": 0.5})
    stale_fp = compute_schedule_fingerprint({"sample_rate": 0.1})
    return (
        _ReconcileMocks(
            enabled=_enabled(
                (sid_legacy, 1, current_fp),
                (sid_stale, 2, current_fp),
                (sid_clean, 3, current_fp),
                (sid_new, 4, current_fp),
            ),
            existing=_existing((sid_legacy, None), (sid_stale, stale_fp), (sid_clean, current_fp)),
        ),
        {"upserted_set": {sid_legacy, sid_stale, sid_new}, "deleted": []},
    )


def _per_scanner_failure() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_a, sid_b, sid_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fp = compute_schedule_fingerprint({})
    return (
        _ReconcileMocks(
            enabled=_enabled((sid_a, 1, fp), (sid_b, 2, fp), (sid_c, 3, fp)),
            existing=_existing(),
            upsert_errors_for_ids={sid_b},
        ),
        {"upserted_set": {sid_a, sid_c}, "failed_upsert": [sid_b]},
    )


def _all_failures() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_a, sid_b, sid_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fp = compute_schedule_fingerprint({})
    return (
        _ReconcileMocks(
            enabled=_enabled((sid_a, 1, fp)),
            existing=_existing((sid_b, fp), (sid_c, fp)),
            upsert_errors_for_ids={sid_a},
            delete_errors_for_ids={sid_b, sid_c},
        ),
        {"raises": ApplicationError},
    )


def _partial_failure() -> tuple[_ReconcileMocks, dict[str, Any]]:
    sid_ok, sid_fail = uuid.uuid4(), uuid.uuid4()
    fp = compute_schedule_fingerprint({})
    return (
        _ReconcileMocks(
            enabled=_enabled((sid_ok, 1, fp), (sid_fail, 2, fp)),
            existing=_existing(),
            upsert_errors_for_ids={sid_fail},
        ),
        {"upserted": [sid_ok], "failed_upsert": [sid_fail]},
    )


@pytest.mark.asyncio
@parameterized.expand(
    [
        (f"{name}_{path}", build, path == "concurrent")
        for name, build in [
            ("new_and_orphan", _new_and_orphan),
            ("in_sync", _in_sync),
            ("drift_and_legacy", _drift_and_legacy),
            ("per_scanner_failure_isolated", _per_scanner_failure),
            ("all_failures_raise", _all_failures),
            ("partial_failure_returns_partial", _partial_failure),
        ]
        for path in ("concurrent", "sequential")
    ]
)
async def test_reconcile_workflow(
    _name: str, build: Callable[[], tuple[_ReconcileMocks, dict[str, Any]]], concurrent_reapers: bool
) -> None:
    mocks, expected = build()
    if expected.get("raises"):
        with pytest.raises(expected["raises"]):
            await _run_reconcile(mocks, concurrent_reapers=concurrent_reapers)
        return
    result = await _run_reconcile(mocks, concurrent_reapers=concurrent_reapers)
    if "upserted_set" in expected:
        assert set(result.upserted) == expected["upserted_set"]
    elif "upserted" in expected:
        assert result.upserted == expected["upserted"]
    if "deleted" in expected:
        assert result.deleted == expected["deleted"]
    assert result.failed_upsert == expected.get("failed_upsert", [])
    assert result.failed_delete == expected.get("failed_delete", [])


@pytest.mark.asyncio
async def test_reconcile_workflow_runs_reapers_without_waiting_for_schedule_sync() -> None:
    sid = uuid.uuid4()
    fp = compute_schedule_fingerprint({"sample_rate": 0.5})
    # The plan only finishes once a reaper has started, so a reaper queued behind the sync deadlocks the tick.
    mocks = _ReconcileMocks(enabled=_enabled((sid, 1, fp)), existing=_existing(), plan_gate=asyncio.Event())
    result = await asyncio.wait_for(_run_reconcile(mocks), timeout=5)
    assert result.upserted == [sid]


@pytest.mark.asyncio
async def test_reconcile_workflow_survives_reap_failure() -> None:
    # The reaper is best-effort: its failure must not block schedule sync, and vice versa.
    sid = uuid.uuid4()
    fp = compute_schedule_fingerprint({"sample_rate": 0.5})
    mocks = _ReconcileMocks(
        enabled=_enabled((sid, 1, fp)),
        existing=_existing(),
        reap_error=RuntimeError("reap boom"),
    )
    result = await _run_reconcile(mocks)
    assert mocks.reap_calls == 1
    assert result.upserted == [sid]
    assert result.failed_upsert == []


@pytest.mark.asyncio
async def test_reconcile_workflow_still_reaps_when_planning_fails() -> None:
    mocks = _ReconcileMocks(
        enabled=[],
        existing=[],
        plan_error=ActivityError(
            "payload too large",
            scheduled_event_id=1,
            started_event_id=2,
            identity="worker",
            activity_type="plan_scanner_schedule_ops_activity",
            activity_id="1",
            retry_state=None,
        ),
    )
    with pytest.raises(ApplicationError, match="planning failed"):
        await _run_reconcile(mocks)
    assert mocks.reap_calls == 1


_ACTIVITIES = "products.replay_vision.backend.temporal.activities.reconciler_activities"


def test_plan_scanner_schedule_ops_caps_each_list_and_puts_missing_before_drifted() -> None:
    fp = compute_schedule_fingerprint({})
    missing = [uuid.uuid4() for _ in range(2)]
    drifted = uuid.uuid4()
    orphans = [uuid.uuid4() for _ in range(3)]
    with (
        patch(f"{_ACTIVITIES}.RECONCILE_MAX_SCHEDULE_UPSERTS_PER_TICK", 2),
        patch(f"{_ACTIVITIES}.RECONCILE_MAX_SCHEDULE_DELETES_PER_TICK", 2),
    ):
        plan = plan_scanner_schedule_ops(
            _enabled(*((sid, 1, fp) for sid in [*missing, drifted])),
            _existing((drifted, "stale"), *((sid, fp) for sid in orphans)),
        )
    assert {op.scanner_id for op in plan.upserts} == set(missing)
    assert len(plan.deletes) == 2
    assert set(plan.deletes) <= set(orphans)


def test_plan_scanner_schedule_ops_varies_which_capped_scanners_go_first() -> None:
    fp = compute_schedule_fingerprint({})
    missing = [uuid.uuid4() for _ in range(20)]
    with patch(f"{_ACTIVITIES}.RECONCILE_MAX_SCHEDULE_UPSERTS_PER_TICK", 2):
        picks = {
            frozenset(
                op.scanner_id
                for op in plan_scanner_schedule_ops(
                    _enabled(*((sid, 1, fp) for sid in missing)), [], random.Random(seed)
                ).upserts
            )
            for seed in range(5)
        }
    assert len(picks) > 1


def test_reconcile_parse_inputs() -> None:
    assert ReconcileScannerSchedulesWorkflow.parse_inputs([]) == ReconcileScannerSchedulesInputs()


@pytest.mark.asyncio
@parameterized.expand([("missing", False, "create"), ("present", True, "update")])
async def test_create_reconciler_schedule_routes_by_existence(_name: str, exists: bool, expected: str) -> None:
    schedule_mod = "products.replay_vision.backend.temporal.schedule"
    with (
        patch(f"{schedule_mod}.a_schedule_exists", AsyncMock(return_value=exists)),
        patch(f"{schedule_mod}.a_create_schedule", AsyncMock()) as create,
        patch(f"{schedule_mod}.a_update_schedule", AsyncMock()) as update,
    ):
        await create_replay_vision_reconciler_schedule(AsyncMock())
    called, skipped = (create, update) if expected == "create" else (update, create)
    called.assert_awaited_once()
    skipped.assert_not_awaited()
    assert called.call_args.args[1] == RECONCILER_SCHEDULE_ID
    schedule = called.call_args.args[2]
    assert schedule.action.workflow == RECONCILER_WORKFLOW_NAME
    assert schedule.action.id == RECONCILER_WORKFLOW_ID
    assert schedule.action.task_queue == settings.REPLAY_VISION_TASK_QUEUE
    assert schedule.action.execution_timeout == RECONCILER_EXECUTION_TIMEOUT
    assert schedule.action.retry_policy.maximum_attempts == 1
    assert schedule.spec.intervals[0].every == RECONCILER_INTERVAL
    assert schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert schedule.policy.catchup_window == RECONCILER_INTERVAL
    if expected == "create":
        assert called.call_args.kwargs["trigger_immediately"] is True
    else:
        assert "trigger_immediately" not in called.call_args.kwargs


class _StubReapHandle:
    def __init__(self, outcome: str) -> None:
        self._outcome = outcome

    async def describe(self):
        if self._outcome == "not_found":
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
        if self._outcome == "rpc_error":
            raise RPCError("boom", RPCStatusCode.INTERNAL, b"")

        class _Desc:
            status = WorkflowExecutionStatus.RUNNING if self._outcome == "open" else WorkflowExecutionStatus.TIMED_OUT

        return _Desc()


class _StubReapTemporal:
    def __init__(self, outcomes: dict[str, str]) -> None:
        self._outcomes = outcomes
        self.described: list[str] = []

    def get_workflow_handle(self, workflow_id: str) -> _StubReapHandle:
        self.described.append(workflow_id)
        return _StubReapHandle(self._outcomes[workflow_id])


def _make_observation(scanner: ReplayScanner, *, session_id: str, status: str, workflow_id: str, age: dt.timedelta):
    observation = ReplayObservation.objects.create(
        scanner=scanner,
        team=scanner.team,
        session_id=session_id,
        status=status,
        workflow_id=workflow_id,
        scanner_snapshot={"scanner_type": "monitor"},
        triggered_by=ObservationTrigger.SCHEDULE,
    )
    ReplayObservation.objects.filter(pk=observation.pk).update(created_at=timezone.now() - age)
    return observation


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_reap_orphaned_observations_activity(org_team) -> None:
    _, team = org_team
    scanner = await sync_to_async(make_scanner)(team)
    stale = OBSERVATION_ORPHAN_CUTOFF + dt.timedelta(minutes=5)

    def _setup() -> dict[str, ReplayObservation]:
        return {
            "pending_gone": _make_observation(
                scanner, session_id="s-pending", status=ObservationStatus.PENDING, workflow_id="wf-gone-1", age=stale
            ),
            "running_timed_out": _make_observation(
                scanner, session_id="s-running", status=ObservationStatus.RUNNING, workflow_id="wf-timed-out", age=stale
            ),
            "no_workflow_id": _make_observation(
                scanner, session_id="s-no-wf", status=ObservationStatus.PENDING, workflow_id="", age=stale
            ),
            # A re-trigger reused the deterministic workflow id and reclaimed this old row — hands off.
            "reclaimed_by_live_run": _make_observation(
                scanner, session_id="s-live", status=ObservationStatus.PENDING, workflow_id="wf-open", age=stale
            ),
            # Temporal couldn't answer — skip rather than reap on uncertainty.
            "describe_error": _make_observation(
                scanner, session_id="s-err", status=ObservationStatus.RUNNING, workflow_id="wf-err", age=stale
            ),
            "too_fresh": _make_observation(
                scanner,
                session_id="s-fresh",
                status=ObservationStatus.RUNNING,
                workflow_id="wf-gone-2",
                age=dt.timedelta(minutes=30),
            ),
        }

    rows = await sync_to_async(_setup)()
    pushed = CollectorRegistry()
    temporal = _StubReapTemporal(
        {"wf-gone-1": "not_found", "wf-timed-out": "closed", "wf-open": "open", "wf-err": "rpc_error"}
    )

    with patch(
        "products.replay_vision.backend.temporal.activities.reap_orphaned_observations.async_connect",
        AsyncMock(return_value=temporal),
    ):
        with patch(
            "products.replay_vision.backend.temporal.metrics.pushed_metrics_registry",
            lambda _job: nullcontext(pushed),
        ):
            reaped = await _live_activity_env().run(reap_orphaned_observations_activity)

    assert reaped == 3
    statuses = {
        key: await sync_to_async(lambda o=obs: ReplayObservation.objects.get(pk=o.pk))() for key, obs in rows.items()
    }
    for key in ("pending_gone", "running_timed_out", "no_workflow_id"):
        assert statuses[key].status == ObservationStatus.FAILED, key
        assert statuses[key].error_reason.startswith("orphaned:"), key
        assert statuses[key].completed_at is not None, key
    for key in ("reclaimed_by_live_run", "describe_error", "too_fresh"):
        assert statuses[key].status == rows[key].status, key
        assert statuses[key].completed_at is None, key
    # The fresh row never reaches Temporal; the empty-workflow-id row is reaped without a describe.
    assert set(temporal.described) == {"wf-gone-1", "wf-timed-out", "wf-open", "wf-err"}
    # The backlog is measured before reaping, so it counts every row the setup left in flight.
    for status in ("pending", "running"):
        assert pushed.get_sample_value("replay_vision_in_flight_observations", {"status": status}) == 3, status
    oldest_pending = pushed.get_sample_value(
        "replay_vision_oldest_in_flight_observation_age_seconds", {"status": "pending"}
    )
    assert oldest_pending is not None and oldest_pending >= stale.total_seconds()


def _make_inline_scanner(team: Team, *, key: str, age: dt.timedelta) -> ReplayScanner:
    scanner = ReplayScanner.all_origins.create(
        team=team,
        name="",
        origin=ScannerOrigin.INLINE,
        inline_key=key,
        scanner_type=ScannerType.MONITOR,
        scanner_config={"prompt": f"p-{key}"},
        model=ScannerModel.GEMINI_3_8_FLASH,
        enabled=False,
        sampling_rate=0.0,
    )
    ReplayScanner.all_origins.filter(pk=scanner.pk).update(created_at=timezone.now() - age)
    return scanner


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_reap_childless_inline_scanners_activity(org_team) -> None:
    # An inline scan mints a scanner just before its scans start, so a scan that then fails to start
    # leaves a permanent row nothing lists and nothing collects. Only childless rows go: one that
    # produced an observation is somebody's answer.
    _, team = org_team
    grace = INLINE_SCANNER_REAP_GRACE + dt.timedelta(minutes=5)

    def _setup() -> dict[str, ReplayScanner]:
        rows = {
            "childless_old": _make_inline_scanner(team, key="a", age=grace),
            "childless_but_claimed": _make_inline_scanner(team, key="d", age=grace),
            "childless_fresh": _make_inline_scanner(team, key="b", age=dt.timedelta(minutes=1)),
            "has_observation": _make_inline_scanner(team, key="c", age=grace),
            "configured": make_scanner(team, name="kept-scanner"),
        }
        _make_observation(
            rows["has_observation"],
            session_id="s-1",
            status=ObservationStatus.PENDING,
            workflow_id="wf-inline",
            age=dt.timedelta(0),
        )
        # A reused scanner whose scan has started but not yet persisted its row holds a claim, and
        # nothing else distinguishes it from a dead one. Reaping it deletes the scanner out from under
        # an accepted scan.
        try_claim_enqueue_slot(
            team_id=team.id,
            scanner_id=rows["childless_but_claimed"].id,
            workflow_id="wf-inflight",
            team_in_flight_rows=0,
            scanner_in_flight_rows=0,
        )
        # A configured scanner with no observations is not the reaper's business at any age.
        ReplayScanner.all_origins.filter(pk=rows["configured"].pk).update(created_at=timezone.now() - grace)
        return rows

    rows = await sync_to_async(_setup)()

    reaped = await _live_activity_env().run(reap_childless_inline_scanners_activity)

    assert reaped == 1
    surviving = await sync_to_async(
        lambda: set(ReplayScanner.all_origins.values_list("id", flat=True)),
    )()
    assert rows["childless_old"].id not in surviving
    for key in ("childless_fresh", "has_observation", "configured", "childless_but_claimed"):
        assert rows[key].id in surviving, key


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_start_launched_scanners_activity(org_team) -> None:
    # The launch signal's receiver never fails a launch, so a failure there leaves the scanner off
    # after the launch has committed. The reconciler starts it on its next tick. A scanner on a
    # draft keeps waiting.
    _, team = org_team

    def _setup() -> tuple[ReplayScanner, ReplayScanner]:
        launched = create_experiment(team, "launched-flag", launched=True, variants=["control", "test"])
        draft = create_experiment(team, "draft-flag", variants=["control", "test"])

        def waiting(name: str, experiment_id: int) -> ReplayScanner:
            return make_scanner(
                team,
                name=name,
                scanner_type=ScannerType.EXPERIMENT,
                enabled=False,
                scanner_config={"prompt": "p", "experiment_id": experiment_id, "start_on_launch": True},
            )

        return waiting("missed-launch", launched.id), waiting("still-draft", draft.id)

    missed, still_waiting = await sync_to_async(_setup)()

    started = await _live_activity_env().run(start_launched_scanners_activity)

    assert started == 1
    await sync_to_async(missed.refresh_from_db)()
    await sync_to_async(still_waiting.refresh_from_db)()
    assert missed.enabled is True
    assert "start_on_launch" not in missed.scanner_config
    assert still_waiting.enabled is False
    assert await _live_activity_env().run(start_launched_scanners_activity) == 0
