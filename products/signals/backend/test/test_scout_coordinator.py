from __future__ import annotations

import random
import hashlib
import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import time_machine
from unittest.mock import AsyncMock, patch

from django.test import override_settings
from django.utils import timezone

import pytest_asyncio
from asgiref.sync import sync_to_async
from parameterized import parameterized
from temporalio.exceptions import ActivityError, WorkflowAlreadyStartedError
from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team, User
from posthog.models.scoping import team_scope
from posthog.models.scoping.manager import TeamScopeError
from posthog.sync import database_sync_to_async
from posthog.test.cascade_delete import delete_skipping_empty_tables
from posthog.utils import get_instance_region

from products.signals.backend.constants import SYSTEM_SCOUT_NAMES
from products.signals.backend.models import (
    SignalReport,
    SignalReportAction,
    SignalScoutBackgroundBand,
    SignalScoutConfig,
    SignalScoutPendingTrigger,
    SignalScoutRun,
    SignalTeamConfig,
)
from products.signals.backend.scout_harness import lazy_seed
from products.signals.backend.scout_harness.config_registry import register_missing_configs
from products.signals.backend.scout_harness.lazy_seed import HARNESS_SEEDED_BY, sync_canonical_skills
from products.signals.backend.scout_harness.limits import (
    AUTO_PAUSE_PROBE_INTERVAL_S,
    CHILD_START_CHUNK_SIZE,
    CRON_START_DELAY_CAP_SECONDS,
    DISPATCH_BATCH_INTERVAL_SECONDS,
    DISPATCH_SMEAR_SECONDS,
    MAX_DISPATCH_SMEAR_SECONDS,
    MAX_ENABLED_SCOUTS_PER_TEAM,
)

# The flag-payload read + per-team cap resolution live in `scout_harness/team_limits.py`; helpers
# defined there are imported and patched there (see `_PAYLOAD_PATH` / `_IS_CLOUD_PATH`).
from products.signals.backend.scout_harness.serializers import SignalScoutConfigUpdateSerializer
from products.signals.backend.scout_harness.team_limits import (
    DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
    DEFAULT_ENROLLED_TEAM_IDS,
    SIGNALS_SCOUT_DISCOVERY_DISTINCT_ID,
    BackgroundBackoff,
    BackgroundBand,
    BackgroundBudget,
    BackgroundEnrollment,
    Enrollment,
    _default_team_config,
    _enrolled_team_ids,
    _parse_background,
    _parse_enrollment,
    _read_flag_payload,
    _resolve_dispatch_smear_seconds,
    _resolve_enrolled,
    _resolve_github_read_access,
    _resolve_global_max_runs_per_tick,
    _resolve_max_runs_per_day,
    _resolve_slot_aligned_dispatch,
    _resolve_withheld_skills,
    _team_configs,
    background_sample_bucket,
    max_enabled_scouts_for_team,
    parse_background_lanes,
    resolve_max_enabled_scouts,
    resolve_sync_seed_inputs,
    withheld_release_arms,
    withheld_release_bucket,
    withheld_release_enrollment_bucket,
    withheld_skills_for_team,
)
from products.signals.backend.temporal.agentic.scout_coordinator import (
    CAPACITY_TICK_EVENT,
    COORDINATOR_INTERVAL_MINUTES,
    DUE_GRACE_SECONDS,
    MAX_RUNS_PER_TICK,
    CoordinatorWorkflowInput,
    CoordinatorWorkflowOutput,
    FetchEnabledRunsInput,
    FetchEnabledRunsOutput,
    PlannedRun,
    SignalsScoutCoordinatorWorkflow,
    StampDispatchedRunsInput,
    _allocate_tick_budget,
    _breaker_paused_configs_by_team,
    _collect_planned_runs,
    _collect_probe_runs,
    _config_start_delay_seconds,
    _dispatch_batches,
    _dispatch_slot,
    _DueRun,
    _overdue_seconds,
    _slot_anchor,
    _stamp_dispatched_runs,
    _start_delay_seconds,
    _tick_capacity_properties,
    drain_pending_workflow_triggers_activity,
    fetch_enabled_signals_scout_runs_activity,
    run_due_signal_report_checks_activity,
    stamp_dispatched_signals_scout_runs_activity,
)
from products.skills.backend.models.skills import LLMSkill
from products.tasks.backend.models import Task, TaskRun

_PAYLOAD_PATH = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"
_IS_CLOUD_PATH = "products.signals.backend.scout_harness.team_limits.is_cloud"
_DREAMING = "signals-scout-dreaming"

# A dispatch instant deliberately off the tick grid, so a stamp that reaches the wall clock is
# distinguishable from one that snapped to a slot.
_DISPATCHED_AT = datetime(2026, 8, 8, 16, 31, 12, tzinfo=UTC)

# When the tick that planned the dispatch started. Distinct from `_DISPATCHED_AT` so a stamp
# anchored on the tick is distinguishable from one that read the clock when its batch ran, and
# off the tick grid too so it can never coincide with a slot anchor.
_TICK_STARTED_AT = datetime(2026, 8, 8, 16, 30, 7, tzinfo=UTC)

# Config ids drawn once and pinned, so slot spread and stability are asserted against fixed input
# rather than a fresh sample per run.
_SLOT_TEST_PKS = [
    "97599cd0-c5d8-457d-ac65-139f71a1eb41",
    "cbbfeb14-54e5-4dc3-b5cc-5f6341e40e36",
    "c01ddd7f-dffa-44f8-88fc-a99c7d8b8302",
    "2d3aee44-2ea5-4e35-bd94-125664596ff4",
    "f6011ab7-2cf9-4488-9bb8-81fbc47e94fb",
    "fcb15539-9802-4a2d-99aa-09fd0103ac53",
    "9fc3e630-5d1a-4836-b102-ca8e7a4633ee",
    "53892108-7c13-4518-bc63-f3e82903ae05",
]

# Enrollment is driven by the `signals-scout` flag payload allowlist. These async tests commit
# (no transaction rollback across the worker thread), so leftover teams from other modules can
# leak in. Enroll only the teams this module created to keep the scan deterministic.
_FLAGGED_TEAM_IDS: set[str] = set()


def _allowlist_payload() -> dict:
    return {"guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS]}


@pytest_asyncio.fixture
async def aorganization():
    organization = await sync_to_async(Organization.objects.create)(
        name=f"SignalsCoordinatorTestOrg-{random.randint(1, 99999)}",
        is_ai_data_processing_approved=True,
    )
    yield organization
    await sync_to_async(delete_skipping_empty_tables)(organization)


@pytest_asyncio.fixture
async def ateam(aorganization):
    team = await sync_to_async(Team.objects.create)(
        organization=aorganization,
        name=f"SignalsCoordinatorTestTeam-{random.randint(1, 99999)}",
    )
    # Scout models use TeamScopedRootMixin (fail-closed); yield inside team_scope
    # so test bodies that touch `Model.objects.X()` find a context.
    # `canonical=True` skips the sync DB resolution lookup (illegal from async).
    _FLAGGED_TEAM_IDS.add(str(team.id))
    with team_scope(team.id, canonical=True):
        yield team
    _FLAGGED_TEAM_IDS.discard(str(team.id))
    await sync_to_async(delete_skipping_empty_tables)(team)


@pytest_asyncio.fixture
async def aother_team(aorganization):
    # Sibling team for cross-team tests; not entered into team_scope (only one scope
    # can be active at a time). Cross-team writes use team_scope(...) explicitly.
    team = await sync_to_async(Team.objects.create)(
        organization=aorganization,
        name=f"SignalsCoordinatorOtherTeam-{random.randint(1, 99999)}",
    )
    _FLAGGED_TEAM_IDS.add(str(team.id))
    yield team
    _FLAGGED_TEAM_IDS.discard(str(team.id))
    await sync_to_async(delete_skipping_empty_tables)(team)


def _create_skill(team: Team, name: str, *, seeded: bool = True) -> LLMSkill:
    # Default to a canonical (harness-seeded) skill — the realistic case; pass seeded=False for a
    # hand-authored custom scout (no `seeded_by` tag), which the seed allowlist must not gate.
    metadata = {"seeded_by": HARNESS_SEEDED_BY} if seeded else {}
    return LLMSkill.objects.create(team=team, name=name, description="d", body="b", metadata=metadata)


def _create_config(team: Team, skill_name: str, **kwargs: Any) -> SignalScoutConfig:
    return SignalScoutConfig.objects.create(team=team, skill_name=skill_name, **kwargs)


@pytest.fixture(autouse=True)
def _flag_on(request):
    """Enroll every team this module created via the `signals-scout` flag payload allowlist.

    Tests covering enrollment itself opt out with `@pytest.mark.flag_off` and set their own
    payload.
    """
    if request.node.get_closest_marker("flag_off"):
        yield
        return
    with patch(_PAYLOAD_PATH, side_effect=lambda *a, **k: _allowlist_payload()):
        yield


@pytest.fixture(autouse=True)
def _stub_canonical_sync(request):
    """Stub `sync_canonical_skills` to a no-op so tests assert on hand-authored skills only.

    Tests that exercise the real sync opt out via `@pytest.mark.real_canonical_sync`.
    """
    if request.node.get_closest_marker("real_canonical_sync"):
        yield
        return
    with patch(
        "products.signals.backend.temporal.agentic.scout_coordinator.sync_canonical_skills",
        return_value=None,
    ):
        yield


async def _run_activity() -> list[PlannedRun]:
    env = ActivityEnvironment()
    output = await env.run(fetch_enabled_signals_scout_runs_activity, FetchEnabledRunsInput())
    return output.planned_runs


# ── Enrollment: the signals-scout flag payload allowlist is the single gate ──────


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"guaranteed_team_ids": [5, 6]}, {5, 6}),
        ({"guaranteed_team_ids": [5, 6], "skip_team_ids": [6]}, {5}),
        ('{"guaranteed_team_ids": [7]}', {7}),  # JSON string payload
        ({"guaranteed_team_ids": []}, set()),  # explicit empty list → intentional drain-all
        ({}, set(DEFAULT_ENROLLED_TEAM_IDS)),  # absent key → defaults
        (None, set(DEFAULT_ENROLLED_TEAM_IDS)),  # no payload → defaults
        ({"guaranteed_team_ids": "nope"}, set(DEFAULT_ENROLLED_TEAM_IDS)),  # wrong type → defaults
        ({"guaranteed_team_ids": [5, 6], "skip_team_ids": "nope"}, {5, 6}),  # bad skip ignored
    ],
)
@pytest.mark.flag_off
def test_enrolled_team_ids_parses_payload(payload, expected):
    # is_cloud → True so the fallback resolves to DEFAULT_ENROLLED_TEAM_IDS (see the
    # off-cloud fail-closed case below).
    with patch(_PAYLOAD_PATH, return_value=payload), patch(_IS_CLOUD_PATH, return_value=True):
        assert _enrolled_team_ids(_read_flag_payload()) == expected


@pytest.mark.flag_off
def test_enrolled_team_ids_uses_match_value_true():
    # The team list lives in the payload, not the release conditions — assert we request the
    # true-variant payload so a group-targeted/disabled flag can't starve discovery.
    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": [9]}) as mock_payload:
        _read_flag_payload()
    args, kwargs = mock_payload.call_args
    assert args[0] == "signals-scout"
    assert args[1] == SIGNALS_SCOUT_DISCOVERY_DISTINCT_ID
    assert kwargs.get("match_value") is True


@pytest.mark.flag_off
def test_enrolled_team_ids_falls_back_to_defaults_on_error():
    with patch(_PAYLOAD_PATH, side_effect=RuntimeError("flag service down")), patch(_IS_CLOUD_PATH, return_value=True):
        assert _enrolled_team_ids(_read_flag_payload()) == set(DEFAULT_ENROLLED_TEAM_IDS)


@pytest.mark.flag_off
@override_settings(DEBUG=False)
def test_enrolled_team_ids_fails_closed_off_cloud():
    # Self-hosted (not cloud, not debug): a missing payload enrolls no one, so the coordinator
    # never starts scout runs for an unintended tenant. An explicit payload is still honored.
    with patch(_IS_CLOUD_PATH, return_value=False):
        with patch(_PAYLOAD_PATH, return_value=None):
            assert _enrolled_team_ids(_read_flag_payload()) == set()
        with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": [5]}):
            assert _enrolled_team_ids(_read_flag_payload()) == {5}


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_team_not_in_allowlist_is_skipped(ateam):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": []}):
        planned = await _run_activity()

    assert planned == []


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_skip_team_ids_drains_an_enrolled_team(ateam):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")

    # Enrolled via guaranteed but overridden by skip → drained.
    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": [ateam.id], "skip_team_ids": [ateam.id]}):
        planned = await _run_activity()

    assert all(p.team_id != ateam.id for p in planned)


# ── Wildcard enrollment: "*" enrolls every team that has enabled scout configs ──────


@pytest.mark.parametrize(
    "guaranteed,skip,expected_wildcard,expected_explicit",
    [
        (["*"], None, True, set()),  # pure wildcard, no explicit ids
        (["*", 5], None, True, {5}),  # wildcard + a force-provisioned id
        ([5, 6], None, False, {5, 6}),  # no wildcard → today's allowlist behaviour
        (["*"], [5], True, set()),  # wildcard with a skip override
        ([], None, False, set()),  # empty list → intentional drain-all, NOT the fallback (cf. None)
        (["*", "nope"], None, False, set(DEFAULT_ENROLLED_TEAM_IDS)),  # bad entry → whole list malformed → fallback
    ],
)
@pytest.mark.flag_off
def test_parse_enrollment_wildcard(guaranteed, skip, expected_wildcard, expected_explicit):
    payload: dict[str, Any] = {"guaranteed_team_ids": guaranteed}
    if skip is not None:
        payload["skip_team_ids"] = skip
    with patch(_PAYLOAD_PATH, return_value=payload), patch(_IS_CLOUD_PATH, return_value=True):
        enrollment = _parse_enrollment(_read_flag_payload())
    assert enrollment.wildcard is expected_wildcard
    assert enrollment.explicit == expected_explicit
    assert enrollment.skip == (set(skip) if skip else set())


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_dispatches_team_with_enabled_config(ateam):
    # A team NOT in any explicit allowlist still runs under "*" purely because it has an enabled
    # scout config (the self-serve gate). Membership assertion: the global wildcard scan can also
    # pick up configs leaked by other committing async tests, so we assert ateam is present, not
    # that it is the only one.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"]}):
        planned = await _run_activity()

    assert any(p.team_id == ateam.id and p.skill_name == "signals-scout-errors" for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_keeps_a_fully_breaker_paused_team_enrolled_for_probes(ateam):
    # A wildcard team whose ONLY scout the breaker paused has no enabled config left, so an
    # enabled-only wildcard scan would drop the team from participation before probe collection
    # ever ran — the promised recovery probe could never dispatch and the lane would stay paused
    # until a human noticed.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(
        ateam,
        "signals-scout-errors",
        status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
        pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
        consecutive_failure_count=5,
        last_run_at=timezone.now() - timedelta(seconds=AUTO_PAUSE_PROBE_INTERVAL_S + 60),
    )

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"]}):
        planned = await _run_activity()

    assert any(p.team_id == ateam.id and p.skill_name == "signals-scout-errors" for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_does_not_auto_seed_a_config_less_team(ateam):
    # Under "*" a team participates only if it ALREADY has configs — the wildcard never seeds from
    # nothing (that's the explicit-id path). A team with a scout skill but no config row is left
    # untouched: no run, and no config is auto-created for it.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"]}):
        planned = await _run_activity()

    assert all(p.team_id != ateam.id for p in planned)
    config_count = await database_sync_to_async(SignalScoutConfig.all_teams.filter(team_id=ateam.id).count)()
    assert config_count == 0


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
@pytest.mark.parametrize("confirmation_pending", [False, True])
async def test_explicit_id_still_seeds_a_config_less_team(ateam, confirmation_pending):
    if confirmation_pending:
        await SignalTeamConfig.objects.aupdate_or_create(team=ateam, defaults={"github_disconnect_id": uuid4()})
    # The contrast to the wildcard case: an explicitly-listed id IS force-provisioned — the tick
    # seeds a config for its scout skill and dispatches it, even with no pre-existing config row.
    # (Canonical sync is stubbed to a no-op, so only the hand-authored skill exists → exactly one
    # config is seeded.)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": [ateam.id]}):
        planned = await _run_activity()

    assert any(p.team_id == ateam.id and p.skill_name == "signals-scout-errors" for p in planned) is (
        not confirmation_pending
    )
    config_count = await database_sync_to_async(SignalScoutConfig.all_teams.filter(team_id=ateam.id).count)()
    assert config_count == int(not confirmation_pending)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_honors_skip_team_ids(ateam):
    # The kill switch still bites under "*": a skipped team with an enabled config is drained.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"], "skip_team_ids": [ateam.id]}):
        planned = await _run_activity()

    assert all(p.team_id != ateam.id for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
@pytest.mark.parametrize("guaranteed_child,skip_child", [(True, False), (False, True)])
async def test_skip_canonicalizes_across_parent_child(ateam, aorganization, guaranteed_child, skip_child):
    # The kill switch must bite even when guaranteed_team_ids and skip_team_ids reference the same
    # project via DIFFERENT ids — one the child env, one the parent. Skip is applied after both sides
    # canonicalize to the parent, so a raw `explicit - skip` (which would miss the cross-id case)
    # can't let a hard-excluded project slip through and run.
    child = await sync_to_async(Team.objects.create)(
        organization=aorganization,
        name=f"SignalsCoordinatorSkipChild-{random.randint(1, 99999)}",
        parent_team=ateam,
    )
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)

    guaranteed_id = child.id if guaranteed_child else ateam.id
    skip_id = child.id if skip_child else ateam.id
    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": [guaranteed_id], "skip_team_ids": [skip_id]}):
        planned = await _run_activity()

    assert all(p.team_id != ateam.id for p in planned)
    await sync_to_async(child.delete)()


# ── Enrollment metadata reflects the wildcard ──────


@pytest.mark.django_db
@pytest.mark.parametrize(
    "wildcard,in_explicit,in_skip,expected",
    [
        (True, False, False, True),  # wildcard → everyone enrolled
        (True, False, True, False),  # skip overrides the wildcard
        (False, True, False, True),  # explicit allowlist
        (False, False, False, False),  # not wildcard, not listed → not enrolled
    ],
)
def test_resolve_enrolled_wildcard(wildcard, in_explicit, in_skip, expected):
    # `_resolve_enrolled` short-circuits on direct set membership before any Team lookup, so a fake
    # id exercises every branch without needing a committed row.
    team_id = 999_999
    enrollment = Enrollment(
        wildcard=wildcard,
        explicit={team_id} if in_explicit else set(),
        skip={team_id} if in_skip else set(),
    )
    assert _resolve_enrolled(team_id, enrollment) is expected


# ── Global per-tick ceiling is flag-tunable ──────


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, MAX_RUNS_PER_TICK),  # no payload → code default
        ({}, MAX_RUNS_PER_TICK),  # absent key → code default
        ({"max_runs_per_tick_global": 5000}, 5000),  # raise the ceiling for a launch blast
        ({"max_runs_per_tick_global": 100}, 100),  # lower it to throttle
        ({"max_runs_per_tick_global": 0}, MAX_RUNS_PER_TICK),  # non-positive → default
        ({"max_runs_per_tick_global": "x"}, MAX_RUNS_PER_TICK),  # wrong type → default
        ({"max_runs_per_tick_global": True}, MAX_RUNS_PER_TICK),  # bool is not a valid int here
    ],
)
def test_resolve_global_max_runs_per_tick(payload, expected):
    assert _resolve_global_max_runs_per_tick(payload, MAX_RUNS_PER_TICK) == expected


# `dispatch_smear_seconds: 0` is the no-deploy kill switch for paced fan-out, so a key that
# silently fails to resolve would leave no way to turn smearing off during an incident.
@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, DISPATCH_SMEAR_SECONDS),  # no payload → code default
        ({}, DISPATCH_SMEAR_SECONDS),  # absent key → code default
        ({"dispatch_smear_seconds": 0}, 0),  # the kill switch: back to a single burst
        ({"dispatch_smear_seconds": 300}, 300),  # narrow the window
        ({"dispatch_smear_seconds": -60}, DISPATCH_SMEAR_SECONDS),  # negative → default
        ({"dispatch_smear_seconds": "0"}, DISPATCH_SMEAR_SECONDS),  # wrong type → default
        ({"dispatch_smear_seconds": False}, DISPATCH_SMEAR_SECONDS),  # bool is not a valid int here
        # A window as long as the tick would start this tick's runs in the next one.
        ({"dispatch_smear_seconds": 1800}, MAX_DISPATCH_SMEAR_SECONDS),
    ],
)
def test_resolve_dispatch_smear_seconds(payload, expected):
    assert _resolve_dispatch_smear_seconds(payload, DISPATCH_SMEAR_SECONDS) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_disabled_config_is_skipped(ateam):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=False)

    assert await _run_activity() == []


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a_scout_at_its_spend_limit_is_left_off_the_due_list(ateam):
    for name in ("signals-scout-errors", "signals-scout-revenue"):
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, spend_limit_usd=Decimal("5.00"), spend_limit_window="week"
        )
    over_limit = await database_sync_to_async(SignalScoutConfig.objects.get)(skill_name="signals-scout-errors")
    task = await database_sync_to_async(Task.objects.create)(team=ateam, title="t", description="d")
    task_run = await database_sync_to_async(TaskRun.objects.create)(task=task, team=ateam)
    await database_sync_to_async(SignalScoutRun.objects.create)(
        task_run=task_run,
        team=ateam,
        scout_config=over_limit,
        skill_name="signals-scout-errors",
        skill_version=1,
        total_spend=Decimal(500),
    )

    with (
        patch("products.signals.backend.scout_harness.spend_limits.scout_spend_limit_enabled", return_value=True),
        patch("products.signals.backend.temporal.agentic.scout_coordinator.posthoganalytics.capture") as capture,
    ):
        planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["signals-scout-revenue"]
    (project,) = (
        call.kwargs["properties"]
        for call in capture.call_args_list
        if call.kwargs["event"] == CAPACITY_TICK_EVENT and call.kwargs["properties"]["project_id"] == ateam.id
    )
    assert (project["due"], project["dispatched"], project["skipped_spend_limit"]) == (1, 1, 1)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a_tick_that_plans_nothing_still_counts_itself(ateam):
    # The zero-plan tick is the one that has to be counted: it is what a stalled fleet looks like,
    # and the dispatch counters stay silent through it.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=False)

    with patch(
        "products.signals.backend.temporal.agentic.scout_coordinator.increment_coordinator_tick"
    ) as increment_tick:
        assert await _run_activity() == []

    increment_tick.assert_called_once_with(0)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("run_live", [False, True])
async def test_a_due_scheduled_run_takes_the_lanes_queued_workflow_triggers(ateam, run_live):
    # Attached, the fires cost no extra run. With a run live, the scheduled run would skip at the
    # runner's single-flight, so the fires stay queued for the drain instead.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    config = await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)
    trigger = await database_sync_to_async(SignalScoutPendingTrigger.all_teams.create)(
        team_id=ateam.id, skill_name="signals-scout-errors", note="Issue #42", received_at=_TICK_STARTED_AT
    )
    if run_live:
        task = await database_sync_to_async(Task.objects.create)(team=ateam, title="t", description="d")
        task_run = await database_sync_to_async(TaskRun.objects.create)(
            task=task, team=ateam, status=TaskRun.Status.IN_PROGRESS
        )
        await database_sync_to_async(SignalScoutRun.objects.create)(
            task_run=task_run, team=ateam, scout_config=config, skill_name="signals-scout-errors", skill_version=1
        )

    planned = await _run_activity()

    assert [(p.skill_name, p.pending_trigger_ids) for p in planned] == [
        ("signals-scout-errors", () if run_live else (str(trigger.id),))
    ]


# ── Auto-register: author a skill, get a scout ──────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_authoring_skill_auto_registers_enabled_config_and_runs(ateam):
    # No config yet — just the authored skill.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")

    planned = await _run_activity()

    config = await database_sync_to_async(SignalScoutConfig.all_teams.get)(team=ateam, skill_name="signals-scout-foo")
    assert config.enabled is True
    assert config.run_interval_minutes == 1440
    assert config.emit is True
    # Never-run row is immediately due, so it's dispatched this tick.
    assert [(p.team_id, p.skill_name) for p in planned] == [(ateam.id, "signals-scout-foo")]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_skill_without_the_prefix_is_not_auto_registered(ateam):
    # Auto-registration is the one job the prefix keeps. A bare-named skill is not a scout until
    # something registers a config for it, so the coordinator neither seeds nor dispatches it.
    await database_sync_to_async(_create_skill)(ateam, "custom-helper")

    assert await _run_activity() == []
    count = await database_sync_to_async(SignalScoutConfig.all_teams.filter(team=ateam).count)()
    assert count == 0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_bare_named_skill_with_a_config_is_dispatched(ateam):
    # The config row is the identity marker, so a scout registered under a name the prefix rule
    # would have rejected runs on its schedule like any other.
    await database_sync_to_async(_create_skill)(ateam, "my-churn-watch", seeded=False)
    await database_sync_to_async(_create_config)(ateam, "my-churn-watch", enabled=True)

    planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["my-churn-watch"]


@pytest.mark.django_db
def test_register_missing_configs_stamps_scout_category():
    # The "author a skill, get it on the Scouts tab" path: auto-registration stamps the server-owned
    # `category` so a custom scout authored via the skills API surfaces in the skills UI.
    org = Organization.objects.create(name="cat-stamp-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="cat-stamp-team")
    with team_scope(team.id, canonical=True):
        scout = _create_skill(team, "signals-scout-custom")
        helper = _create_skill(team, "custom-helper")
        assert scout.category == ""
        stamped_before = scout.updated_at

        register_missing_configs(team.id)

        scout.refresh_from_db()
        helper.refresh_from_db()
        assert scout.category == "scout"
        assert scout.updated_at > stamped_before
        # Non-scout skills are left untouched.
        assert helper.category == ""


@pytest.mark.django_db
def test_register_missing_configs_reports_bare_named_scouts_as_live():
    # The return value is what the coordinator dispatches from. It has to cover a scout that
    # already holds a config under a bare name, not just the prefixed skills scanned for seeding.
    org = Organization.objects.create(name="bare-name-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="bare-name-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, "signals-scout-prefixed")
        bare = _create_skill(team, "my-churn-watch", seeded=False)
        _create_config(team, "my-churn-watch")
        _create_config(team, "orphan-watch")

        live = register_missing_configs(team.id)

        # The orphan has a config but no skill, so it stays out of the dispatchable set.
        assert live == {"signals-scout-prefixed", "my-churn-watch"}
        # A bare-named scout reaches the skills UI's Scouts tab too.
        bare.refresh_from_db()
        assert bare.category == "scout"


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "live_name,ghost_name",
    [
        ("signals-scout-live", "signals-scout-ghost"),
        # Liveness reads the config's skill rather than the name, so the same guard has to hold
        # for a bare-named scout.
        ("my-live-watch", "my-ghost-watch"),
    ],
)
async def test_config_whose_skill_is_gone_is_skipped(ateam, live_name, ghost_name):
    # A config whose skill was deleted (or is no longer latest) must not be dispatched — its
    # child workflow would only fail in load_skill_for_run every tick.
    await database_sync_to_async(_create_skill)(ateam, live_name)
    await database_sync_to_async(_create_config)(ateam, live_name, enabled=True)
    await database_sync_to_async(_create_config)(ateam, ghost_name, enabled=True)

    planned = await _run_activity()

    assert [p.skill_name for p in planned] == [live_name]


# ── Background enrollment: one scout on a pilot cohort, set up without a person asking ──────

_GENERAL = "signals-scout-general"


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, None),
        ({}, None),
        ({"background": "nope"}, None),
        ({"background": {"enabled": True, "team_ids": "nope"}}, None),  # malformed list must not drain the pilot
        ({"background": {"enabled": True, "team_ids": [1, True]}}, None),
        ({"background": {"enabled": True, "skill_name": " ", "team_ids": [1]}}, None),
        (
            {"background": {"enabled": True, "team_ids": [1, 2]}},
            BackgroundEnrollment(True, _GENERAL, frozenset({1, 2}), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK),
        ),
        (
            {
                "background": {
                    "enabled": "true",
                    "skill_name": "signals-scout-errors",
                    "team_ids": [],
                    "interval_minutes": 0,
                    "max_new_teams_per_tick": "5",
                }
            },
            BackgroundEnrollment(
                False, "signals-scout-errors", frozenset(), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK
            ),
        ),
        (
            {"background": {"enabled": True, "team_ids": [3], "interval_minutes": 720, "max_new_teams_per_tick": 2}},
            BackgroundEnrollment(True, _GENERAL, frozenset({3}), 720, 2),
        ),
        (
            # A malformed band drops out alone and never costs the block its `team_ids`.
            {
                "background": {
                    "enabled": True,
                    "team_ids": [3],
                    "bands": {
                        "1": {"percent": 5, "interval_minutes": 10080},
                        "2": {"percent": 101},
                        "3": {"percent": True},
                        "4": "nope",
                    },
                }
            },
            BackgroundEnrollment(
                True,
                _GENERAL,
                frozenset({3}),
                None,
                DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
                {1: BackgroundBand(percent=5, interval_minutes=10080)},
            ),
        ),
        (
            {"background": {"enabled": True, "team_ids": [3], "bands": ["1"]}},
            BackgroundEnrollment(True, _GENERAL, frozenset({3}), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK),
        ),
        (
            {
                "background": {
                    "enabled": True,
                    "team_ids": [3],
                    "backoff": {"enabled": True, "factor": 2, "max_interval_minutes": 129600},
                }
            },
            BackgroundEnrollment(
                True,
                _GENERAL,
                frozenset({3}),
                None,
                DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
                backoff=BackgroundBackoff(factor=2, max_interval_minutes=129600),
            ),
        ),
        (
            # A malformed backoff turns the backoff off and never costs the block its `team_ids`.
            {"background": {"enabled": True, "team_ids": [3], "backoff": {"enabled": True, "factor": 1}}},
            BackgroundEnrollment(True, _GENERAL, frozenset({3}), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK),
        ),
        (
            {"background": {"enabled": True, "team_ids": [3], "budget": {"max_runs_per_day": 0}}},
            BackgroundEnrollment(
                True,
                _GENERAL,
                frozenset({3}),
                None,
                DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
                budget=BackgroundBudget(max_runs_per_day=0),
            ),
        ),
        (
            {
                "background": {
                    "enabled": True,
                    "team_ids": [3],
                    "budget": {"max_runs_per_day": 2000, "max_runs_per_tick": "100"},
                }
            },
            BackgroundEnrollment(
                True,
                _GENERAL,
                frozenset({3}),
                None,
                DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
                budget=BackgroundBudget(max_runs_per_day=2000),
            ),
        ),
        (
            # A malformed budget means no lane budget and never costs the block its `team_ids`.
            {"background": {"enabled": True, "team_ids": [3], "budget": {"max_runs_per_day": -1}}},
            BackgroundEnrollment(True, _GENERAL, frozenset({3}), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK),
        ),
    ],
)
def test_parse_background(payload, expected):
    assert _parse_background(payload) == expected


_ANOMALY = "signals-scout-anomaly-detection"
_LEGACY_LANE = BackgroundEnrollment(True, _GENERAL, frozenset({1}), None, DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK)
_ANOMALY_LANE = BackgroundEnrollment(
    True,
    _ANOMALY,
    frozenset({2}),
    360,
    DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
    audience=SignalScoutBackgroundBand.Audience.SET_UP,
    require_precheck=True,
)


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({}, None),
        ({"background": {"enabled": True, "team_ids": [1]}}, (_LEGACY_LANE,)),
        (
            {
                "background": {"enabled": True, "team_ids": [9]},
                "background_lanes": [
                    {"skill_name": _GENERAL, "enabled": True, "team_ids": [1]},
                    {
                        "skill_name": _ANOMALY,
                        "enabled": True,
                        "audience": "set_up",
                        "team_ids": [2],
                        "interval_minutes": 360,
                        "require_precheck": True,
                    },
                ],
            },
            (_LEGACY_LANE, _ANOMALY_LANE),
        ),
        ({"background_lanes": []}, ()),
        # Each of these must not read as removed lanes, because a removed lane pauses its configs.
        ({"background_lanes": {"skill_name": _GENERAL}}, None),
        ({"background_lanes": [{"skill_name": _GENERAL, "team_ids": [1]}, {"team_ids": [2]}]}, None),
        ({"background_lanes": [{"skill_name": _GENERAL, "team_ids": "nope"}]}, None),
        ({"background_lanes": [{"skill_name": _GENERAL, "audience": "everyone"}]}, None),
        ({"background_lanes": [{"skill_name": _GENERAL}, {"skill_name": _GENERAL}]}, None),
    ],
)
def test_parse_background_lanes(payload, expected):
    assert parse_background_lanes(payload) == expected


@pytest.mark.parametrize("team_id", [1, 2, 12345])
def test_background_sample_bucket_salt(team_id):
    def bucket(salt: str) -> int:
        return int.from_bytes(hashlib.sha256(salt.encode()).digest()[:8], "big") % 100

    assert background_sample_bucket(team_id, _GENERAL) == bucket(f"signals-scout-background:{team_id}")
    assert background_sample_bucket(team_id, _ANOMALY) == bucket(f"signals-scout-background:{_ANOMALY}:{team_id}")


@pytest.mark.parametrize(
    "budget,runs_last_24h,expected",
    [
        (BackgroundBudget(max_runs_per_day=2000), 0, 42),  # the day spreads over 48 ticks
        (BackgroundBudget(max_runs_per_day=2000, max_runs_per_tick=100), 0, 100),
        (BackgroundBudget(max_runs_per_day=2000, max_runs_per_tick=100), 1950, 50),
        (BackgroundBudget(max_runs_per_day=2000, max_runs_per_tick=100), 2100, 0),
        (BackgroundBudget(max_runs_per_day=0, max_runs_per_tick=100), 0, 0),
    ],
)
def test_background_budget_tick_allowance(budget, runs_last_24h, expected):
    assert budget.tick_allowance(runs_last_24h) == expected


def _background(
    team_ids: set[int],
    *,
    enabled: bool = True,
    max_new: int = 5,
    bands: dict[int, BackgroundBand] | None = None,
    backoff: BackgroundBackoff | None = None,
    budget: BackgroundBudget | None = None,
) -> BackgroundEnrollment:
    return BackgroundEnrollment(enabled, _GENERAL, frozenset(team_ids), 720, max_new, bands or {}, backoff, budget)


def _lanes(*lanes: BackgroundEnrollment | None) -> tuple[BackgroundEnrollment, ...] | None:
    return None if lanes == (None,) else tuple(lane for lane in lanes if lane is not None)


def _backoffs(backoff: BackgroundBackoff | None) -> dict[str, BackgroundBackoff]:
    return {_GENERAL: backoff} if backoff is not None else {}


_WEEK_MINUTES = 7 * 24 * 60
_BACKOFF = BackgroundBackoff(factor=2, max_interval_minutes=90 * 24 * 60)


_NO_ENROLLMENT = Enrollment(wildcard=False, explicit=set(), skip=set())


@pytest.mark.django_db
class TestBackgroundEnrollment:
    def _team(self, **org_fields) -> Team:
        org = Organization.objects.create(
            name="background-org", **{"is_ai_data_processing_approved": True, **org_fields}
        )
        return Team.objects.create(organization=org, name="background-team")

    @pytest.mark.parametrize(
        "org_fields",
        [{"is_ai_data_processing_approved": False}, {"is_active": False}, {"is_pending_deletion": True}],
    )
    def test_creates_only_the_background_config_on_teams_that_can_run(self, org_fields):
        approved, refused = self._team(), self._team(**org_fields)

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(_background({approved.id, refused.id})))

        configs = list(SignalScoutConfig.all_teams.filter(team__in=[approved, refused]))
        assert [(c.team_id, c.skill_name, c.managed_by, c.run_interval_minutes) for c in configs] == [
            (approved.id, _GENERAL, SignalScoutConfig.ManagedBy.BACKGROUND, 720)
        ]

    def test_max_new_teams_per_tick_spreads_setup_over_ticks(self):
        teams = [self._team(), self._team()]
        background = _background({t.id for t in teams}, max_new=1)

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(background))
        assert SignalScoutConfig.all_teams.filter(team__in=teams).count() == 1

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(background))
        assert SignalScoutConfig.all_teams.filter(team__in=teams).count() == 2

    @pytest.mark.parametrize(
        "org_fields,block,expect_dispatch",
        [
            ({}, "enabled", True),
            ({"is_ai_data_processing_approved": False}, "enabled", False),  # consent withdrawn after setup
            ({"is_active": False}, "enabled", False),
            ({"is_pending_deletion": True}, "enabled", False),
            ({"is_active": None}, "enabled", True),
            ({"is_pending_deletion": None}, "enabled", True),
            ({}, "disabled", False),  # kill switch
            ({}, "absent", False),  # explicit enrollment alone never runs a background config
            ({}, "requires_missing_precheck", False),  # the general scout ships no default pre-check
        ],
    )
    def test_dispatch_is_gated_on_the_organization_and_the_block(self, org_fields, block, expect_dispatch):
        team = self._team(**org_fields)
        with team_scope(team.id, canonical=True):
            _create_skill(team, _GENERAL)
            _create_config(team, _GENERAL, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND)
        background = (
            None
            if block == "absent"
            else dataclasses.replace(
                _background({team.id}, enabled=block != "disabled"),
                require_precheck=block == "requires_missing_precheck",
            )
        )
        enrollment = Enrollment(wildcard=False, explicit={team.id}, skip=set())

        with patch("products.signals.backend.temporal.agentic.scout_coordinator.register_missing_configs") as seed:
            seed.return_value = {_GENERAL}
            planned = _collect_planned_runs(enrollment, background_lanes=_lanes(background))

        expected = [PlannedRun(team_id=team.id, skill_name=_GENERAL)] if expect_dispatch else []
        assert planned == expected

    def test_departed_team_is_paused_and_resumes_when_listed_again(self):
        team = self._team()
        with team_scope(team.id, canonical=True):
            background_config = _create_config(team, _GENERAL, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND)
            user_config = _create_config(team, "signals-scout-errors")

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(_background(set(), enabled=False)))

        background_config.refresh_from_db()
        user_config.refresh_from_db()
        assert background_config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert background_config.pause_reason == SignalScoutConfig.PauseReason.BACKGROUND_REMOVED
        assert user_config.status == SignalScoutConfig.Status.ACTIVE

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(_background({team.id})))

        background_config.refresh_from_db()
        assert background_config.status == SignalScoutConfig.Status.ACTIVE
        assert background_config.enabled is True

    def test_each_lane_pauses_only_its_own_configs(self):
        general_team, anomaly_team = self._team(), self._team()
        with team_scope(general_team.id, canonical=True):
            general_config = _create_config(general_team, _GENERAL, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND)
        with team_scope(anomaly_team.id, canonical=True):
            anomaly_config = _create_config(anomaly_team, _ANOMALY, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND)
        general_lane = _background({general_team.id}, enabled=False)
        anomaly_lane = dataclasses.replace(general_lane, skill_name=_ANOMALY, team_ids=frozenset({anomaly_team.id}))

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(general_lane, anomaly_lane))

        general_config.refresh_from_db()
        anomaly_config.refresh_from_db()
        assert (general_config.status, anomaly_config.status) == (
            SignalScoutConfig.Status.ACTIVE,
            SignalScoutConfig.Status.ACTIVE,
        )

        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(general_lane))

        general_config.refresh_from_db()
        anomaly_config.refresh_from_db()
        assert general_config.status == SignalScoutConfig.Status.ACTIVE
        assert anomaly_config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert anomaly_config.pause_reason == SignalScoutConfig.PauseReason.BACKGROUND_REMOVED

    @pytest.mark.parametrize("with_second_lane", [False, True])
    def test_each_lane_samples_its_own_audience(self, with_second_lane):
        (not_set_up_team,) = self._banded_teams(1, 1)
        (set_up_team,) = self._banded_teams(1, 1, audience=SignalScoutBackgroundBand.Audience.SET_UP)
        bands = {1: BackgroundBand(percent=100, interval_minutes=None)}
        general_lane = _background(set(), bands=bands)
        anomaly_lane = dataclasses.replace(
            general_lane, skill_name=_ANOMALY, audience=SignalScoutBackgroundBand.Audience.SET_UP
        )

        lanes = _lanes(general_lane, anomaly_lane) if with_second_lane else _lanes(general_lane)
        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=lanes)

        created = set(
            SignalScoutConfig.all_teams.filter(team__in=[not_set_up_team, set_up_team]).values_list(
                "team_id", "skill_name"
            )
        )
        expected = {(not_set_up_team.id, _GENERAL)}
        if with_second_lane:
            expected.add((set_up_team.id, _ANOMALY))
        assert created == expected

    def _banded_teams(
        self, band: int, count: int, audience: str = SignalScoutBackgroundBand.Audience.NOT_SET_UP
    ) -> list[Team]:
        teams = [self._team() for _ in range(count)]
        now = timezone.now()
        for team in teams:
            SignalScoutBackgroundBand.all_teams.create(team=team, band=band, audience=audience, computed_at=now)
        return teams

    def test_band_sampling_keeps_earlier_picks_as_the_percent_rises(self):
        teams = self._banded_teams(2, 30)
        buckets = {team.id: background_sample_bucket(team.id) for team in teams}

        def sampled(percent: int) -> set[int]:
            bands = {2: BackgroundBand(percent=percent, interval_minutes=20160)}
            _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(_background(set(), max_new=100, bands=bands)))
            return set(
                SignalScoutConfig.all_teams.filter(
                    team__in=teams, status=SignalScoutConfig.Status.ACTIVE, skill_name=_GENERAL
                ).values_list("team_id", flat=True)
            )

        low, high = sampled(30), sampled(70)

        assert low == {team_id for team_id, bucket in buckets.items() if bucket < 30}
        assert high == {team_id for team_id, bucket in buckets.items() if bucket < 70}
        assert low < high
        assert set(
            SignalScoutConfig.all_teams.filter(team__in=teams).values_list("background_band", "run_interval_minutes")
        ) == {(2, 20160)}

    def test_band_at_zero_pauses_band_configs_but_not_team_managed_or_hand_picked_ones(self):
        banded, taken_over, hand_picked = self._banded_teams(1, 3)
        with team_scope(banded.id, canonical=True):
            banded_config = _create_config(
                banded, _GENERAL, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND, background_band=1
            )
        with team_scope(taken_over.id, canonical=True):
            taken_over_config = _create_config(taken_over, _GENERAL, background_band=1)
        with team_scope(hand_picked.id, canonical=True):
            hand_picked_config = _create_config(
                hand_picked, _GENERAL, managed_by=SignalScoutConfig.ManagedBy.BACKGROUND
            )

        bands = {1: BackgroundBand(percent=0, interval_minutes=None)}
        _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(_background({hand_picked.id}, bands=bands)))

        for config in (banded_config, taken_over_config, hand_picked_config):
            config.refresh_from_db()
        assert banded_config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert banded_config.pause_reason == SignalScoutConfig.PauseReason.BACKGROUND_REMOVED
        assert taken_over_config.status == SignalScoutConfig.Status.ACTIVE
        assert hand_picked_config.status == SignalScoutConfig.Status.ACTIVE
        assert hand_picked_config.background_band is None

    def _weekly_background_config(self, team: Team, **kwargs: Any) -> SignalScoutConfig:
        with team_scope(team.id, canonical=True):
            _create_skill(team, _GENERAL)
            return _create_config(
                team,
                _GENERAL,
                managed_by=SignalScoutConfig.ManagedBy.BACKGROUND,
                run_interval_minutes=_WEEK_MINUTES,
                **kwargs,
            )

    def _tick(
        self, team: Team, config: SignalScoutConfig, background: BackgroundEnrollment, at: datetime, *, runs: bool
    ) -> bool:
        with time_machine.travel(at, tick=False):
            planned = _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(background))
            _stamp_dispatched_runs(planned, dispatched_at=at, backoffs=_backoffs(background.backoff))
        dispatched = PlannedRun(team_id=team.id, skill_name=_GENERAL) in planned
        if dispatched and runs:
            self._record_run(team, config, at + timedelta(minutes=1))
        return dispatched

    def _record_run(
        self,
        team: Team,
        config: SignalScoutConfig,
        at: datetime,
        metadata: dict | None = None,
        total_spend: Decimal | None = None,
    ) -> None:
        with time_machine.travel(at, tick=False):
            task = Task.objects.create(
                team=team,
                title="scout run",
                description="scout run",
                origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            )
            SignalScoutRun.all_teams.create(
                task_run=TaskRun.objects.create(task=task, team=team),
                team=team,
                scout_config=config,
                skill_name=_GENERAL,
                skill_version=1,
                metadata=metadata or {},
                total_spend=total_spend,
            )

    def test_a_background_scout_at_its_spend_limit_is_skipped_before_the_lane_budget(self):
        at = datetime(2026, 3, 2, tzinfo=UTC)
        with time_machine.travel(at, tick=False):
            limited_team, other_team = self._team(), self._team()
            # Never run, so the lane budget would admit it first if it stayed on the due list.
            limited = self._weekly_background_config(
                limited_team, spend_limit_usd=Decimal("5.00"), spend_limit_window="week"
            )
            self._weekly_background_config(other_team, last_run_at=at - timedelta(days=8))
        self._record_run(limited_team, limited, at - timedelta(days=1), total_spend=Decimal(500))
        background = _background(
            {limited_team.id, other_team.id}, budget=BackgroundBudget(max_runs_per_day=10, max_runs_per_tick=1)
        )

        with (
            time_machine.travel(at, tick=False),
            patch("products.signals.backend.scout_harness.spend_limits.scout_spend_limit_enabled", return_value=True),
            patch("products.signals.backend.temporal.agentic.scout_coordinator.posthoganalytics.capture") as capture,
        ):
            planned = _collect_planned_runs(_NO_ENROLLMENT, background_lanes=_lanes(background))

        assert planned == [PlannedRun(team_id=other_team.id, skill_name=_GENERAL)]
        (limited_project,) = [
            c.kwargs["properties"]
            for c in capture.call_args_list
            if c.kwargs["event"] == CAPACITY_TICK_EVENT and c.kwargs["properties"]["project_id"] == limited_team.id
        ]
        assert (limited_project["due"], limited_project["skipped_spend_limit"]) == (0, 1)

    @parameterized.expand(
        [
            ("absent", None, [True, True, True]),
            ("partly_spent", BackgroundBudget(max_runs_per_day=4, max_runs_per_tick=10), [True, True, False]),
            ("exhausted", BackgroundBudget(max_runs_per_day=2, max_runs_per_tick=10), [False, False, False]),
        ]
    )
    def test_lane_budget_defers_in_priority_order(self, _name, budget, expected):
        at = datetime(2026, 3, 2, tzinfo=UTC)
        with time_machine.travel(at, tick=False):
            never_run_team, engaged_team, backed_off_team, person_team = (self._team() for _ in range(4))
            never_run = self._weekly_background_config(never_run_team)
            # Less overdue than the backed-off config, but level 0 dispatches first.
            self._weekly_background_config(engaged_team, last_run_at=at - timedelta(days=8))
            backed_off = self._weekly_background_config(
                backed_off_team, last_run_at=at - timedelta(days=60), background_backoff_level=2
            )
            with team_scope(person_team.id, canonical=True):
                _create_skill(person_team, "signals-scout-errors")
                _create_config(person_team, "signals-scout-errors")
        for hours_ago, metadata in (
            (1, {"managed_by": "background"}),
            (2, {"managed_by": "background"}),
            (3, {}),
            (25, {"managed_by": "background"}),
        ):
            self._record_run(backed_off_team, backed_off, at - timedelta(hours=hours_ago), metadata)
        self._record_run(never_run_team, never_run, at - timedelta(hours=1), {})
        background = _background(
            {never_run_team.id, engaged_team.id, backed_off_team.id}, backoff=_BACKOFF, budget=budget
        )

        with (
            time_machine.travel(at, tick=False),
            patch(
                "products.signals.backend.temporal.agentic.scout_coordinator.register_missing_configs",
                return_value={"signals-scout-errors"},
            ),
            patch("products.signals.backend.temporal.agentic.scout_coordinator.posthoganalytics.capture") as capture,
        ):
            planned = _collect_planned_runs(
                Enrollment(wildcard=False, explicit={person_team.id}, skip=set()), background_lanes=_lanes(background)
            )

        assert [
            PlannedRun(team_id=team.id, skill_name=_GENERAL) in planned
            for team in (never_run_team, engaged_team, backed_off_team)
        ] == expected
        assert PlannedRun(team_id=person_team.id, skill_name="signals-scout-errors") in planned
        (properties,) = [
            c.kwargs["properties"]
            for c in capture.call_args_list
            if c.kwargs["event"] == "signals_scout_background_tick"
        ]
        assert {
            key: properties[key]
            for key in ("skill_name", "due", "dispatched", "deferred", "runs_last_24h", "never_run_due")
        } == {
            "skill_name": _GENERAL,
            "due": 3,
            "dispatched": sum(expected),
            "deferred": 3 - sum(expected),
            "runs_last_24h": None if budget is None else 2,
            "never_run_due": 1,
        }

    @parameterized.expand(
        [
            ("runs_back_off_to_the_cap", True, [7, 14, 28, 56, 90, 90, 90]),
            # A child that skips (quota, daily report limit) creates no run, so the level never rises.
            ("skipped_runs_stay_weekly", False, [7, 7, 7, 7, 7, 7, 7]),
        ]
    )
    def test_unengaged_dispatches_over_400_days(self, _name, runs, expected_gaps):
        team = self._team()
        config = self._weekly_background_config(team)
        # Start on the config's own weekly slot, so the first stamp lands exactly on the start day.
        start = _slot_anchor(str(config.pk), _WEEK_MINUTES, datetime(2026, 1, 5, tzinfo=UTC))
        background = _background({team.id}, backoff=_BACKOFF)

        dispatch_days = [
            day for day in range(400) if self._tick(team, config, background, start + timedelta(days=day), runs=runs)
        ]

        gaps = [later - earlier for earlier, later in zip(dispatch_days, dispatch_days[1:])]
        assert gaps[:7] == expected_gaps
        config.refresh_from_db()
        assert config.run_interval_minutes == _WEEK_MINUTES

    @parameterized.expand(
        [
            ("engaged_resets_to_weekly", True, SignalScoutConfig.ManagedBy.BACKGROUND, _BACKOFF, True, 0),
            ("unengaged_stays_backed_off", False, SignalScoutConfig.ManagedBy.BACKGROUND, _BACKOFF, False, 3),
            ("no_backoff_block_runs_weekly", False, SignalScoutConfig.ManagedBy.BACKGROUND, None, True, 3),
            ("team_managed_never_backs_off", False, SignalScoutConfig.ManagedBy.TEAM, _BACKOFF, True, 3),
        ]
    )
    def test_backed_off_config_eight_days_after_its_last_run(
        self, _name, engaged, managed_by, backoff, expect_dispatch, expected_level
    ):
        team = self._team()
        last_run_at = datetime(2026, 3, 2, tzinfo=UTC)
        config = self._weekly_background_config(team, last_run_at=last_run_at, background_backoff_level=3)
        SignalScoutConfig.all_teams.filter(pk=config.pk).update(managed_by=managed_by)
        if engaged:
            with time_machine.travel(last_run_at + timedelta(days=2), tick=False):
                report = SignalReport.objects.create(team=team, title="A report", summary="Something")
                user = User.objects.create(email=f"member-{team.id}@example.com")
                SignalReportAction.record(
                    team_id=team.id,
                    report_id=str(report.pk),
                    user_id=user.pk,
                    action_type=SignalReportAction.ActionType.VIEW,
                )
        at = last_run_at + timedelta(days=8)
        enrollment = (
            Enrollment(wildcard=False, explicit={team.id}, skip=set())
            if managed_by == SignalScoutConfig.ManagedBy.TEAM
            else _NO_ENROLLMENT
        )

        with (
            time_machine.travel(at, tick=False),
            patch(
                "products.signals.backend.temporal.agentic.scout_coordinator.register_missing_configs",
                return_value={_GENERAL},
            ),
        ):
            planned = _collect_planned_runs(
                enrollment, background_lanes=_lanes(_background({team.id}, backoff=backoff))
            )
            _stamp_dispatched_runs(planned, dispatched_at=at, backoffs=_backoffs(backoff))

        assert (PlannedRun(team_id=team.id, skill_name=_GENERAL) in planned) is expect_dispatch
        config.refresh_from_db()
        assert config.background_backoff_level == expected_level

    @parameterized.expand([("acknowledgement_lost", False), ("failed_between_writes", True)])
    def test_retried_stamp_raises_the_level_once(self, _name, first_attempt_fails):
        team = self._team()
        last_run_at = datetime(2026, 3, 2, tzinfo=UTC)
        config = self._weekly_background_config(team, last_run_at=last_run_at)
        self._record_run(team, config, last_run_at + timedelta(minutes=1))
        planned = [PlannedRun(team_id=team.id, skill_name=_GENERAL)]
        at = last_run_at + timedelta(days=7)

        with time_machine.travel(at, tick=False):
            if first_attempt_fails:
                with (
                    patch(
                        "products.signals.backend.temporal.agentic.scout_coordinator.DateTimeField",
                        side_effect=RuntimeError("stamp failed"),
                    ),
                    pytest.raises(RuntimeError),
                ):
                    _stamp_dispatched_runs(planned, dispatched_at=at, backoffs=_backoffs(_BACKOFF))
            else:
                _stamp_dispatched_runs(planned, dispatched_at=at, backoffs=_backoffs(_BACKOFF))
            _stamp_dispatched_runs(planned, dispatched_at=at, backoffs=_backoffs(_BACKOFF))

        config.refresh_from_db()
        assert config.background_backoff_level == 1
        assert config.last_run_at == at


# ── Schedule: deterministic due-check, no sampling ──────────────────────────────


@pytest.mark.django_db
class TestFailureStreakProbeCollection:
    # The half-open side of the breaker. The pause itself removes the lane from the normal
    # `enabled=True` dispatch query, so if probe collection regresses — wrong reason scope,
    # wrong cooldown arithmetic, a human pause probed — a wedged lane either never recovers
    # or a deliberately-paused scout keeps burning sandbox leases.
    @parameterized.expand(
        [
            (
                "cooldown_elapsed_probes",
                SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                SignalScoutConfig.PauseReason.REPEATED_FAILURES,
                AUTO_PAUSE_PROBE_INTERVAL_S + 60,
                True,
            ),
            (
                "inside_cooldown_holds",
                SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                SignalScoutConfig.PauseReason.REPEATED_FAILURES,
                AUTO_PAUSE_PROBE_INTERVAL_S - 60,
                False,
            ),
            (
                "user_pause_is_never_probed",
                SignalScoutConfig.Status.PAUSED_BY_USER,
                None,
                AUTO_PAUSE_PROBE_INTERVAL_S + 60,
                False,
            ),
            (
                "another_writers_pause_is_never_probed",
                SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                SignalScoutConfig.PauseReason.NO_OUTPUT,
                AUTO_PAUSE_PROBE_INTERVAL_S + 60,
                False,
            ),
        ]
    )
    def test_only_the_breakers_own_cooled_down_pauses_are_probed(
        self,
        _name: str,
        status: SignalScoutConfig.Status,
        pause_reason: SignalScoutConfig.PauseReason | None,
        last_run_seconds_ago: int,
        expect_probe: bool,
    ) -> None:
        now = timezone.now()
        team = Team.objects.create(organization=Organization.objects.create(name="probe-org"), name="probe-team")
        with team_scope(team.id, canonical=True):
            _create_config(
                team,
                "signals-scout-general",
                status=status,
                pause_reason=pause_reason,
                consecutive_failure_count=5,
                last_run_at=now - timedelta(seconds=last_run_seconds_ago),
            )

        paused_by_team = _breaker_paused_configs_by_team()
        probes = _collect_probe_runs(paused_by_team.get(team.id, []), {"signals-scout-general"}, now)

        assert [p.skill_name for p in probes] == (["signals-scout-general"] if expect_probe else [])

    def test_a_lane_paused_after_a_backdated_stamp_still_serves_its_full_cooldown(self) -> None:
        # The run that trips the breaker is dispatched while the lane is still enabled, so it is
        # stamped with a slot anchor that can sit up to a full period before the trip. Reading the
        # cooldown off `last_run_at` alone then makes a lane paused seconds ago look a day cold,
        # and it probes on the very next tick instead of serving the cooldown.
        now = timezone.now()
        team = Team.objects.create(organization=Organization.objects.create(name="probe-org"), name="probe-team")
        with team_scope(team.id, canonical=True):
            _create_config(
                team,
                "signals-scout-general",
                status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
                consecutive_failure_count=5,
                last_run_at=now - timedelta(seconds=AUTO_PAUSE_PROBE_INTERVAL_S + 3600),
                status_changed_at=now - timedelta(minutes=5),
            )

        paused_by_team = _breaker_paused_configs_by_team()
        probes = _collect_probe_runs(paused_by_team.get(team.id, []), {"signals-scout-general"}, now)

        assert probes == []


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "org_fields,expect_dispatch",
    [
        ({"is_ai_data_processing_approved": True}, True),
        ({"is_ai_data_processing_approved": False}, False),
        ({"is_ai_data_processing_approved": None}, False),
        ({"is_active": False}, False),
        ({"is_pending_deletion": True}, False),
        ({"is_active": None}, True),
        ({"is_pending_deletion": None}, True),
    ],
)
async def test_planning_dispatches_a_probe_for_a_breaker_paused_lane(ateam, aorganization, org_fields, expect_dispatch):
    # Wiring guard for the whole half-open path: a lane the breaker paused is invisible to the
    # `enabled=True` dispatch query, so only `_collect_probe_runs` inside `_collect_planned_runs`
    # can bring it back — if that call is dropped, a wedged lane whose cause was fixed stays
    # paused forever with no human in the loop.
    # Without AI data processing consent every output is dropped, and the tasks backend refuses
    # every run of a deactivated or deleting organization, so neither lane may dispatch.
    await Organization.objects.filter(pk=aorganization.pk).aupdate(**org_fields)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-errors")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-errors", enabled=True)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-broken")
    await database_sync_to_async(_create_config)(
        ateam,
        "signals-scout-broken",
        status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
        pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
        consecutive_failure_count=5,
        last_run_at=timezone.now() - timedelta(seconds=AUTO_PAUSE_PROBE_INTERVAL_S + 60),
    )

    planned = await _run_activity()

    expected = ["signals-scout-broken", "signals-scout-errors"] if expect_dispatch else []
    assert [p.skill_name for p in planned] == expected


class TestCronScheduleDueCheck:
    @parameterized.expand(
        [
            (
                "before_project_local_slot",
                "America/Toronto",
                "2026-07-21T12:59:00+00:00",
                "2026-07-20T13:05:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "0 9 * * *",
                None,
            ),
            (
                "after_project_local_slot",
                "America/Toronto",
                "2026-07-21T13:01:00+00:00",
                "2026-07-20T13:05:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "0 9 * * *",
                60.0,
            ),
            (
                "after_spring_dst_change",
                "America/Toronto",
                "2026-03-08T13:01:00+00:00",
                "2026-03-07T14:05:00+00:00",
                "2026-03-07T13:00:00+00:00",
                "0 9 * * *",
                60.0,
            ),
            (
                "deferred_across_next_day_keeps_original_slot",
                "America/Toronto",
                "2026-07-22T13:01:00+00:00",
                "2026-07-20T13:05:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "0 9 * * *",
                86460.0,
            ),
            (
                "schedule_saved_after_today_slot",
                "America/Toronto",
                "2026-07-21T15:00:00+00:00",
                "2026-07-20T13:05:00+00:00",
                "2026-07-21T14:00:00+00:00",
                "0 9 * * *",
                None,
            ),
            (
                "midnight_catch_up_does_not_skip_next_day",
                "America/Toronto",
                "2026-07-23T03:46:00+00:00",
                "2026-07-22T04:01:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "45 23 * * *",
                60.0,
            ),
            (
                "twice_daily_second_slot_becomes_due_same_day",
                "America/Toronto",
                "2026-07-21T21:01:00+00:00",
                "2026-07-21T13:05:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "0 9,17 * * *",
                60.0,
            ),
            (
                "weekday_schedule_not_due_on_weekend",
                "America/Toronto",
                "2026-07-25T14:00:00+00:00",
                "2026-07-24T13:05:00+00:00",
                "2026-07-20T12:00:00+00:00",
                "0 9 * * 1-5",
                None,
            ),
        ]
    )
    def test_cron_schedule_uses_project_timezone_and_schedule_slots(
        self,
        _name: str,
        timezone_name: str,
        now_iso: str,
        last_run_iso: str,
        schedule_changed_at_iso: str,
        run_cron_schedule: str,
        expected_overdue_seconds: float | None,
    ) -> None:
        config = SignalScoutConfig(
            run_interval_minutes=1440,
            run_cron_schedule=run_cron_schedule,
            last_run_at=datetime.fromisoformat(last_run_iso),
            schedule_changed_at=datetime.fromisoformat(schedule_changed_at_iso),
        )

        overdue_seconds = _overdue_seconds(config, datetime.fromisoformat(now_iso), ZoneInfo(timezone_name))

        assert overdue_seconds == expected_overdue_seconds

    def test_unrelated_edit_does_not_defer_overdue_scheduled_run(self) -> None:
        # An emit/enabled-only save bumps `updated_at` but not `schedule_changed_at` — the
        # due-check must keep measuring from the missed slot, not re-anchor to the edit.
        config = SignalScoutConfig(
            run_interval_minutes=1440,
            run_cron_schedule="0 9 * * *",
            last_run_at=datetime.fromisoformat("2026-07-20T13:05:00+00:00"),
            schedule_changed_at=datetime.fromisoformat("2026-07-19T12:00:00+00:00"),
            updated_at=datetime.fromisoformat("2026-07-21T14:00:00+00:00"),
        )

        overdue_seconds = _overdue_seconds(
            config, datetime.fromisoformat("2026-07-21T15:00:00+00:00"), ZoneInfo("America/Toronto")
        )

        assert overdue_seconds == 7200.0

    def test_invalid_cron_expression_falls_back_to_rolling_interval(self) -> None:
        # Only reachable via out-of-band writes (the API validates on write), but a bad row
        # must degrade to the rolling schedule instead of killing the coordinator tick.
        config = SignalScoutConfig(
            run_interval_minutes=1440,
            run_cron_schedule="not a cron",
            last_run_at=datetime.fromisoformat("2026-07-20T12:00:00+00:00"),
        )

        overdue_seconds = _overdue_seconds(
            config, datetime.fromisoformat("2026-07-21T13:00:00+00:00"), ZoneInfo("America/Toronto")
        )

        assert overdue_seconds == 3600.0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_config_within_interval_is_not_due(ateam):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", enabled=True, run_interval_minutes=1440, last_run_at=timezone.now()
    )

    assert await _run_activity() == []


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "seconds_short,expected_skill_names",
    [
        (5, ["signals-scout-foo"]),  # within grace — stamp jitter shouldn't halve cadence
        (120, []),  # beyond grace — genuinely not due yet
    ],
)
async def test_due_check_grace_boundary(ateam, seconds_short, expected_skill_names):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    last_run = timezone.now() - timedelta(minutes=60) + timedelta(seconds=seconds_short)
    await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", enabled=True, run_interval_minutes=60, last_run_at=last_run
    )

    planned = await _run_activity()

    assert [p.skill_name for p in planned] == expected_skill_names


def _ceil_to_tick(moment: datetime) -> datetime:
    tick = timedelta(minutes=COORDINATOR_INTERVAL_MINUTES)
    ticks = -(-int(moment.timestamp()) // int(tick.total_seconds()))
    return datetime.fromtimestamp(ticks * tick.total_seconds(), tz=UTC)


class TestSlotAlignedDispatchAnchors:
    # Dispatch used to anchor on the post-fan-out wall clock, which made `last_run_at` absorb each
    # tick's latency: once the creep passed `DUE_GRACE_SECONDS` a cohort missed its usual tick and
    # re-anchored on the next one, merging into that tick's cohort, and the larger wave then made
    # the next slip more likely. These pin the two properties that replace it — anchors land on the
    # tick grid, and a cohort sharing a tick is spread over the interval rather than kept together.

    @parameterized.expand([(1440,), (720,), (60,), (45,), (15,)])
    def test_anchor_is_a_grid_point_no_more_than_one_interval_behind_the_tick(self, interval: int) -> None:
        # The bound is what makes the next due time land in `(this tick, this tick + interval]`: an
        # anchor in the future would stall the scout, one further back would re-dispatch it at once.
        tick_start = datetime(2026, 8, 8, 16, 30, tzinfo=UTC)
        for config_pk in _SLOT_TEST_PKS:
            anchor = _slot_anchor(config_pk, interval, tick_start + timedelta(seconds=97))
            assert anchor <= tick_start
            assert tick_start - anchor < timedelta(minutes=interval)
            assert int(anchor.timestamp()) % (COORDINATOR_INTERVAL_MINUTES * 60) == 0

    @parameterized.expand(
        [(30, 30), (31, 30), (45, 60), (60, 60), (61, 60), (75, 90), (100, 120), (720, 720), (1440, 1440)]
    )
    def test_steady_state_cadence_matches_the_tick_grid(self, interval: int, expected_gap: int) -> None:
        # The slot period has to equal the gap the grid actually produces, or the anchor drags the
        # scout onto a shorter schedule than its owner configured, every dispatch, forever. Two
        # ways to get it wrong, both caught here: rounding the interval down (a 75-minute scout
        # dispatches hourly) and ignoring DUE_GRACE_SECONDS (a 31-minute scout comes due at 30
        # minutes exactly, so its period is one tick, not two).
        config_pk = _SLOT_TEST_PKS[0]
        dispatched_at = _slot_anchor(config_pk, interval, datetime(2026, 8, 8, 16, 30, tzinfo=UTC))
        for _ in range(4):
            due_at = dispatched_at + timedelta(minutes=interval, seconds=-DUE_GRACE_SECONDS)
            next_tick = _ceil_to_tick(due_at)
            assert next_tick - dispatched_at == timedelta(minutes=expected_gap)
            dispatched_at = _slot_anchor(config_pk, interval, next_tick)

    def test_slot_does_not_move_between_processes(self) -> None:
        # Pinned rather than recomputed: a switch to the builtin `hash()` would still be stable
        # within one worker and reshuffle the whole fleet on every restart.
        assert _dispatch_slot("97599cd0-c5d8-457d-ac65-139f71a1eb41", 1440) == 28

    def test_a_cohort_sharing_one_tick_is_spread_across_the_interval(self) -> None:
        dispatched_at = datetime(2026, 8, 8, 16, 31, 12, tzinfo=UTC)
        anchors = {_slot_anchor(config_pk, 1440, dispatched_at) for config_pk in _SLOT_TEST_PKS}
        assert len(anchors) > len(_SLOT_TEST_PKS) / 2

    def test_dispatch_at_its_own_slot_re_anchors_on_that_slot(self) -> None:
        # The steady state, and the property the ratchet lacked: a scout dispatched at its slot
        # anchors exactly there however long planning and fan-out took, so nothing accumulates.
        config_pk = _SLOT_TEST_PKS[0]
        slot_start = _slot_anchor(config_pk, 1440, datetime(2026, 8, 8, 16, 30, tzinfo=UTC))
        assert _slot_anchor(config_pk, 1440, slot_start + timedelta(days=1, seconds=214)) == slot_start + timedelta(
            days=1
        )

    def test_a_deferred_dispatch_anchors_back_on_the_slot_it_missed(self) -> None:
        # A run held back by a per-team cap or a missed tick used to re-anchor wherever it landed,
        # which is how cohorts merged; it now returns to its own slot.
        config_pk = _SLOT_TEST_PKS[0]
        slot_start = _slot_anchor(config_pk, 1440, datetime(2026, 8, 8, 16, 30, tzinfo=UTC))
        assert _slot_anchor(config_pk, 1440, slot_start + timedelta(hours=3)) == slot_start


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, True),
        ({}, True),
        ({"slot_aligned_dispatch": False}, False),
        ({"slot_aligned_dispatch": True}, True),
        ({"slot_aligned_dispatch": "false"}, True),  # not a literal bool → the default posture
        ({"slot_aligned_dispatch": 0}, True),
    ],
)
def test_resolve_slot_aligned_dispatch(payload, expected):
    assert _resolve_slot_aligned_dispatch(payload) is expected


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_overdue_config_is_planned_without_stamping(ateam):
    # Planning only selects due runs — it must NOT advance last_run_at. The schedule is
    # stamped after dispatch (see test_stamp_activity_advances_dispatched_configs) so a
    # fan-out failure can't suppress a scout for a full interval.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    old = timezone.now() - timedelta(minutes=2000)
    config = await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", enabled=True, run_interval_minutes=1440, last_run_at=old
    )

    planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["signals-scout-foo"]
    refreshed = await database_sync_to_async(SignalScoutConfig.all_teams.get)(pk=config.pk)
    assert refreshed.last_run_at == old


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "inactivity_backoff,expected_planned",
    [
        ({"enabled": True, "factor": 2, "max_interval_minutes": 30 * 24 * 60}, []),
        ({"enabled": False}, ["signals-scout-foo"]),
    ],
)
async def test_a_scout_the_inactivity_sweep_slowed_is_due_at_its_slowed_interval(
    ateam, inactivity_backoff, expected_planned
):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    await database_sync_to_async(_create_config)(
        ateam,
        "signals-scout-foo",
        enabled=True,
        run_interval_minutes=1440,
        last_run_at=timezone.now() - timedelta(days=2, hours=1),
        inactivity_backoff_level=2,
    )
    payload = {**_allowlist_payload(), "default_team_config": {"inactivity_backoff": inactivity_backoff}}

    with patch(_PAYLOAD_PATH, side_effect=lambda *a, **k: payload):
        planned = await _run_activity()

    assert [p.skill_name for p in planned] == expected_planned


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_stamp_activity_advances_dispatched_configs_to_their_slot_anchor(ateam):
    # The stamp must advance the schedule, and must land on the config's slot rather than the wall
    # clock: stamping `now()` let fan-out latency accumulate on `last_run_at` until whole cohorts
    # slipped onto a later tick and merged there.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    old = _DISPATCHED_AT - timedelta(minutes=2000)
    config = await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", enabled=True, run_interval_minutes=1440, last_run_at=old
    )

    with time_machine.travel(_DISPATCHED_AT, tick=False):
        env = ActivityEnvironment()
        await env.run(
            stamp_dispatched_signals_scout_runs_activity,
            StampDispatchedRunsInput(dispatched_runs=[PlannedRun(team_id=ateam.id, skill_name="signals-scout-foo")]),
        )

    refreshed = await database_sync_to_async(SignalScoutConfig.all_teams.get)(pk=config.pk)
    assert refreshed.last_run_at == _slot_anchor(str(config.pk), 1440, _DISPATCHED_AT)
    assert refreshed.last_run_at != _DISPATCHED_AT
    assert refreshed.last_run_at > old


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_kwargs",
    [
        # A cron scout's `last_run_at` is the reference croniter picks the next slot from, so
        # moving it back could re-select the slot this dispatch just fulfilled and double the run.
        {"enabled": True, "run_cron_schedule": "30 16 * * *"},
        # A disabled config here is a lane the failure breaker paused and the coordinator is
        # probing; its `last_run_at` is the probe cooldown clock, which backdating would shorten.
        {"enabled": False},
        {"enabled": True, "inactivity_backoff_level": 2},
    ],
)
async def test_stamp_activity_keeps_the_wall_clock_for_cron_and_probed_configs(ateam, config_kwargs):
    # `dispatched_at` is the tick's start time, and it has to reach the write: a batch dispatched
    # minutes into the smear would otherwise push a cron scout's croniter reference past the next
    # occurrence, silently costing it that run.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    config = await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", run_interval_minutes=1440, **config_kwargs
    )

    with time_machine.travel(_DISPATCHED_AT, tick=False):
        env = ActivityEnvironment()
        await env.run(
            stamp_dispatched_signals_scout_runs_activity,
            StampDispatchedRunsInput(
                dispatched_runs=[PlannedRun(team_id=ateam.id, skill_name="signals-scout-foo")],
                dispatched_at=_TICK_STARTED_AT,
            ),
        )

    refreshed = await database_sync_to_async(SignalScoutConfig.all_teams.get)(pk=config.pk)
    assert refreshed.last_run_at == _TICK_STARTED_AT


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_stamp_activity_falls_back_to_the_wall_clock_when_slot_alignment_is_off(ateam):
    # `slot_aligned_dispatch: false` is the only way back to the previous stamping behaviour
    # without a deploy, so it has to reach the write.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-foo")
    config = await database_sync_to_async(_create_config)(
        ateam, "signals-scout-foo", enabled=True, run_interval_minutes=1440
    )
    payload = {**_allowlist_payload(), "slot_aligned_dispatch": False}

    with time_machine.travel(_DISPATCHED_AT, tick=False), patch(_PAYLOAD_PATH, side_effect=lambda *a, **k: payload):
        env = ActivityEnvironment()
        await env.run(
            stamp_dispatched_signals_scout_runs_activity,
            StampDispatchedRunsInput(dispatched_runs=[PlannedRun(team_id=ateam.id, skill_name="signals-scout-foo")]),
        )

    refreshed = await database_sync_to_async(SignalScoutConfig.all_teams.get)(pk=config.pk)
    assert refreshed.last_run_at == _DISPATCHED_AT


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_all_due_skills_run_no_sampling(ateam):
    # Every due scout runs — there's no per-tick sampling anymore.
    names = ["signals-scout-alpha", "signals-scout-beta", "signals-scout-gamma"]
    for name in names:
        await database_sync_to_async(_create_skill)(ateam, name)

    planned = await _run_activity()

    assert sorted(p.skill_name for p in planned) == names


# ── Cost bound: most-overdue first under the cap ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_cap_dispatches_most_overdue_first(ateam):
    now = timezone.now()
    # Three due scouts, descending overdue-ness; cap to 2 → the two most overdue win.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-most")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-mid")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-least")
    await database_sync_to_async(_create_config)(
        ateam, "signals-scout-most", enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=10)
    )
    await database_sync_to_async(_create_config)(
        ateam, "signals-scout-mid", enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=5)
    )
    await database_sync_to_async(_create_config)(
        ateam, "signals-scout-least", enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=2)
    )

    with patch("products.signals.backend.temporal.agentic.scout_coordinator.MAX_RUNS_PER_TICK", 2):
        planned = await _run_activity()

    assert sorted(p.skill_name for p in planned) == ["signals-scout-mid", "signals-scout-most"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_per_team_tick_cap_defers_overflow(ateam):
    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    with patch("products.signals.backend.scout_harness.team_limits.MAX_RUNS_PER_TEAM_PER_TICK", 2):
        planned = await _run_activity()

    assert sorted(p.skill_name for p in planned) == ["signals-scout-mid", "signals-scout-most"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_global_cap_is_split_fairly_across_teams(ateam, aother_team):
    # Team A has three due scouts, all more overdue than team B's two. With the global cap
    # at 3, pure most-overdue-first would hand A the whole tick; round-robin must give B a
    # slot in the first round.
    now = timezone.now()
    for name, hours in [("signals-scout-a1", 30), ("signals-scout-a2", 20), ("signals-scout-a3", 10)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _seed_other():
        with team_scope(aother_team.id, canonical=True):
            for name, hours in [("signals-scout-b1", 5), ("signals-scout-b2", 4)]:
                _create_skill(aother_team, name)
                _create_config(
                    aother_team, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
                )

    await database_sync_to_async(_seed_other)()

    with patch("products.signals.backend.temporal.agentic.scout_coordinator.MAX_RUNS_PER_TICK", 3):
        planned = await _run_activity()

    assert sorted((p.team_id, p.skill_name) for p in planned) == [
        (ateam.id, "signals-scout-a1"),
        (ateam.id, "signals-scout-a2"),
        (aother_team.id, "signals-scout-b1"),
    ]


# ── Per-team config overrides via the flag payload (optional, opt-in per team) ───


@pytest.mark.parametrize(
    "payload,expected",
    [
        # String keys (JSON object keys) coerced to int; arbitrary config blob kept verbatim.
        (
            {"team_configs": {"5": {"max_runs_per_tick": 10}, "6": {"max_runs_per_tick": 3}}},
            {5: {"max_runs_per_tick": 10}, 6: {"max_runs_per_tick": 3}},
        ),
        ('{"team_configs": {"9": {"max_runs_per_tick": 7}}}', {9: {"max_runs_per_tick": 7}}),  # JSON string payload
        ({"team_configs": {"5": "nope"}}, {}),  # non-dict config value dropped
        ({"team_configs": "nope"}, {}),  # wrong type → empty
        ({}, {}),  # absent key → existing behaviour (no overrides)
        (None, {}),  # no payload → no overrides
    ],
)
@pytest.mark.flag_off
def test_team_configs_parses_payload(payload, expected):
    with patch(_PAYLOAD_PATH, return_value=payload):
        assert _team_configs(_read_flag_payload()) == expected


@pytest.mark.flag_off
def test_team_configs_falls_back_to_empty_on_error():
    # A read error never breaks dispatch — every team falls back to the global default cap.
    with patch(_PAYLOAD_PATH, side_effect=RuntimeError("flag service down")):
        assert _team_configs(_read_flag_payload()) == {}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_per_team_config_cap_override_takes_precedence(ateam):
    # Three due scouts. A `team_configs` override caps THIS team at 1/tick (below the global
    # default of 50), so only its single most-overdue scout dispatches — proving the per-team
    # override is read from the flag payload and takes precedence.
    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "team_configs": {str(ateam.id): {"max_runs_per_tick": 1}},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["signals-scout-most"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_team_without_config_override_keeps_global_default(ateam):
    # An override set for a DIFFERENT team must not affect this one — it keeps the global
    # default. Both this team's due scouts dispatch (global default of 50 is not exceeded).
    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "team_configs": {"999999": {"max_runs_per_tick": 1}},  # some other team
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    assert sorted(p.skill_name for p in planned) == ["signals-scout-mid", "signals-scout-most"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_per_team_config_override_keyed_by_child_env_applies_to_parent(ateam, aorganization):
    # An operator enrolls a child environment id (the same id they'd list in guaranteed_team_ids).
    # Planning canonicalizes that child to its parent project, so a team_configs override keyed by
    # the child id must be canonicalized the same way to land on the parent. Cap at 1/tick via the
    # child-keyed override and assert only the most-overdue scout dispatches.
    child = await sync_to_async(Team.objects.create)(
        organization=aorganization,
        name=f"SignalsCoordinatorChildEnv-{random.randint(1, 99999)}",
        parent_team=ateam,
    )

    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [child.id],
            "team_configs": {str(child.id): {"max_runs_per_tick": 1}},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["signals-scout-most"]

    await sync_to_async(child.delete)()


# ── Enabled-scout ceiling via the flag payload (max_enabled_scouts) ──────────────


@pytest.mark.parametrize(
    "layers,expected",
    [
        ([{"max_enabled_scouts": 500}, {"max_enabled_scouts": 300}], 500),  # project override wins
        ([{}, {"max_enabled_scouts": 300}], 300),  # fleet default when the project sets none
        ([{}, {}], MAX_ENABLED_SCOUTS_PER_TEAM),  # neither layer → the code fallback
        ([], MAX_ENABLED_SCOUTS_PER_TEAM),  # no layers at all → the code fallback
        (None, MAX_ENABLED_SCOUTS_PER_TEAM),
        # Every invalid shape falls through to the next layer rather than binding, so a typo can
        # neither widen nor narrow what a project may switch on.
        ([{"max_enabled_scouts": None}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": 0}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": -5}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": 1.5}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": "500"}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": True}, {"max_enabled_scouts": 300}], 300),
        ([{"max_enabled_scouts": 0}, {"max_enabled_scouts": "nope"}], MAX_ENABLED_SCOUTS_PER_TEAM),
    ],
)
def test_resolve_max_enabled_scouts(layers, expected):
    assert resolve_max_enabled_scouts(layers) == expected


@pytest.mark.django_db
@pytest.mark.flag_off
def test_max_enabled_scouts_for_team_falls_back_when_the_flag_read_fails(team):
    # A flag outage must leave the ceiling at the code fallback rather than at zero, or every
    # enable on every project would start failing.
    with patch(_PAYLOAD_PATH, side_effect=Exception("flag service down")):
        assert max_enabled_scouts_for_team(team.id) == MAX_ENABLED_SCOUTS_PER_TEAM


@pytest.mark.django_db
@pytest.mark.flag_off
def test_max_enabled_scouts_for_team_is_per_project(team):
    # Two projects, one override: the listed project gets the raised ceiling and the other keeps
    # the fleet default, which is the whole point of moving this off a global constant.
    other = Team.objects.create(organization=team.organization, name="SignalsCapOtherProject")
    payload = {
        "default_team_config": {"max_enabled_scouts": 300},
        "team_configs": {str(team.id): {"max_enabled_scouts": 500}},
    }

    with patch(_PAYLOAD_PATH, return_value=payload):
        assert max_enabled_scouts_for_team(team.id) == 500
        assert max_enabled_scouts_for_team(other.id) == 300

    other.delete()


@pytest.mark.django_db
@pytest.mark.flag_off
@pytest.mark.parametrize("key_parent_too", [False, True])
def test_max_enabled_scouts_for_team_resolves_child_environment_keys(team, key_parent_too):
    # Scout rows live on the parent project, so an override keyed on a child environment has to
    # canonicalize onto it. An explicit parent-keyed entry still wins over the child's.
    child = Team.objects.create(organization=team.organization, name="SignalsCapChildEnv", parent_team=team)
    team_configs: dict[str, dict] = {str(child.id): {"max_enabled_scouts": 400}}
    if key_parent_too:
        team_configs[str(team.id)] = {"max_enabled_scouts": 700}

    with patch(_PAYLOAD_PATH, return_value={"team_configs": team_configs}):
        resolved = max_enabled_scouts_for_team(team.id)

    assert resolved == (700 if key_parent_too else 400)

    child.delete()


# ── Fleet-wide default config via the flag payload (default_team_config) ──────────


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"default_team_config": {"max_runs_per_tick": 1}}, {"max_runs_per_tick": 1}),
        ('{"default_team_config": {"max_runs_per_tick": 2}}', {"max_runs_per_tick": 2}),  # JSON string payload
        ({"default_team_config": "nope"}, {}),  # wrong type → empty
        ({}, {}),  # absent key → no fleet default
        (None, {}),  # no payload → no fleet default
    ],
)
@pytest.mark.flag_off
def test_default_team_config_parses_payload(payload, expected):
    with patch(_PAYLOAD_PATH, return_value=payload):
        assert _default_team_config(_read_flag_payload()) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "team_override_cap,expected_names",
    [
        # No per-team entry → the fleet-wide default_team_config (cap 1) binds.
        (None, ["signals-scout-most"]),
        # A valid per-team override beats the fleet default, so all three dispatch.
        (3, ["signals-scout-least", "signals-scout-mid", "signals-scout-most"]),
        # An invalid per-team override falls through to the fleet default (cap 1).
        ("nope", ["signals-scout-most"]),
    ],
)
async def test_default_team_config_resolution(ateam, team_override_cap, expected_names):
    # A fleet-wide `default_team_config` caps every enrolled team at 1/tick; a per-team
    # `team_configs` override takes precedence when present and valid, else the fleet default
    # still binds. Three scouts due (10h/5h/2h overdue) make the resolved cap observable.
    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _payload(*_a, **_k):
        payload: dict[str, Any] = {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"max_runs_per_tick": 1},
        }
        if team_override_cap is not None:
            payload["team_configs"] = {str(ateam.id): {"max_runs_per_tick": team_override_cap}}
        return payload

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    assert sorted(p.skill_name for p in planned) == sorted(expected_names)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload_caps,expect_fresh_enabled",
    [
        # The fleet default caps the project at one enabled scout, so the fresh one registers paused.
        ({"default_team_config": {"max_enabled_scouts": 1}}, False),
        # A per-project override raises the ceiling above the fleet default, so it registers enabled.
        (
            {"default_team_config": {"max_enabled_scouts": 1}, "team_configs": {"max_enabled_scouts": 5}},
            True,
        ),
        # An invalid per-project override falls through to the fleet default rather than widening.
        (
            {"default_team_config": {"max_enabled_scouts": 1}, "team_configs": {"max_enabled_scouts": 0}},
            False,
        ),
    ],
)
async def test_auto_register_honours_the_flag_configured_enabled_cap(ateam, payload_caps, expect_fresh_enabled):
    # Registration reads the same `max_enabled_scouts` layers the API enforces, so a project given
    # more capacity in the flag gets its next scout enabled instead of parked.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-existing")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-existing", enabled=True)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-fresh")

    def _payload(*_a, **_k):
        payload: dict[str, Any] = {"guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS]}
        payload["default_team_config"] = payload_caps["default_team_config"]
        if "team_configs" in payload_caps:
            payload["team_configs"] = {str(ateam.id): payload_caps["team_configs"]}
        return payload

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        await _run_activity()

    fresh = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.get(team_id=ateam.id, skill_name="signals-scout-fresh")
    )()
    assert fresh.enabled is expect_fresh_enabled


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_auto_register_past_enabled_cap_creates_disabled_config(ateam):
    # One enabled scout puts the team at the (patched) cap; a freshly authored skill must
    # still get a config row — but disabled, so it adds no spend and isn't planned.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-existing")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-existing", enabled=True)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-fresh")

    with patch("products.signals.backend.scout_harness.team_limits.MAX_ENABLED_SCOUTS_PER_TEAM", 1):
        planned = await _run_activity()

    fresh = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.get(team_id=ateam.id, skill_name="signals-scout-fresh")
    )()
    assert fresh.enabled is False
    assert sorted(p.skill_name for p in planned) == ["signals-scout-existing"]


# ── Seed posture via the flag (enabled_skills allowlist + interval) ───────────────


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "default_cfg,team_cfg,skills,expected_enabled",
    [
        # An allowlist enables only the listed canonical scout; the rest seed disabled.
        # (error-tracking / surveys are real on-disk canonical names, so the tag gates them.)
        (
            {"enabled_skills": ["signals-scout-general"]},
            None,
            [("signals-scout-general", True), ("signals-scout-error-tracking", True), ("signals-scout-surveys", True)],
            {"signals-scout-general": True, "signals-scout-error-tracking": False, "signals-scout-surveys": False},
        ),
        # No allowlist → every scout enables (back-compat, unchanged from before seed posture).
        (
            {},
            None,
            [("signals-scout-general", True), ("signals-scout-error-tracking", True)],
            {"signals-scout-general": True, "signals-scout-error-tracking": True},
        ),
        # A per-team override widens the fleet default for one team (close-partner case).
        (
            {"enabled_skills": ["signals-scout-general"]},
            {"enabled_skills": ["signals-scout-general", "signals-scout-error-tracking"]},
            [("signals-scout-general", True), ("signals-scout-error-tracking", True), ("signals-scout-surveys", True)],
            {"signals-scout-general": True, "signals-scout-error-tracking": True, "signals-scout-surveys": False},
        ),
        # A malformed per-team override falls back to the fleet default, not "no allowlist".
        (
            {"enabled_skills": ["signals-scout-general"]},
            {"enabled_skills": "signals-scout-general"},
            [("signals-scout-general", True), ("signals-scout-error-tracking", True)],
            {"signals-scout-general": True, "signals-scout-error-tracking": False},
        ),
        # A hand-authored custom scout (no seeded_by tag) auto-enables even under an allowlist.
        (
            {"enabled_skills": ["signals-scout-general"]},
            None,
            [("signals-scout-general", True), ("signals-scout-custom", False)],
            {"signals-scout-general": True, "signals-scout-custom": True},
        ),
        # A duplicated canonical scout keeps the seeded_by tag but on a non-canonical name, so it's
        # treated as custom and still auto-enables (not gated by the allowlist).
        (
            {"enabled_skills": ["signals-scout-general"]},
            None,
            [("signals-scout-general", True), ("signals-scout-general-copy", True)],
            {"signals-scout-general": True, "signals-scout-general-copy": True},
        ),
    ],
)
async def test_seed_posture_enabled_map(ateam, default_cfg, team_cfg, skills, expected_enabled):
    # Which scouts seed enabled vs disabled, across allowlist / no-allowlist / per-team-override /
    # malformed-override / custom-scout / duplicated-scout scenarios. `skills` is
    # (name, seeded_with_harness_tag) pairs; only a tag AND an on-disk canonical name = gated.
    for name, seeded in skills:
        await database_sync_to_async(_create_skill)(ateam, name, seeded=seeded)

    def _payload(*_a, **_k):
        payload: dict[str, Any] = {"guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS]}
        if default_cfg:
            payload["default_team_config"] = default_cfg
        if team_cfg is not None:
            payload["team_configs"] = {str(ateam.id): team_cfg}
        return payload

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        await _run_activity()

    rows = await database_sync_to_async(
        lambda: {c.skill_name: c.enabled for c in SignalScoutConfig.all_teams.filter(team_id=ateam.id)}
    )()
    assert rows == expected_enabled


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "interval,expected",
    [
        (1440, 1440),  # in-bounds cadence is stamped on the auto-enabled scout
        (20, None),  # below the 30-min model floor → ignored, model default kept
        (99999, None),  # above the 43200-min ceiling → ignored, model default kept
    ],
)
async def test_seed_enabled_interval_validates_bounds(ateam, interval, expected):
    # enabled_interval_minutes sets the cadence on allowlisted scouts, but only within the model's
    # 30–43200 bounds (get_or_create bypasses validators); out-of-range falls back to the default.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-general")

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"enabled_skills": ["signals-scout-general"], "enabled_interval_minutes": interval},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        await _run_activity()

    general = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.get(team_id=ateam.id, skill_name="signals-scout-general")
    )()
    assert general.enabled is True
    if expected is not None:
        assert general.run_interval_minutes == expected
    else:
        # Unchanged from the model default (not the out-of-range value).
        assert general.run_interval_minutes != interval


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_seed_launch_cadence_stamped_on_disabled_canonical(ateam):
    # Option B: a canonical scout that seeds DISABLED under the allowlist still gets the launch
    # cadence stamped, so when the user later toggles it on it runs at the flag cadence, not the
    # model default. The launch cadence here (720) is deliberately distinct from the 1440 model
    # default so the assertion proves the flag value was stamped, not the fallback. general is
    # allowlisted (enabled); error-tracking is gated (disabled).
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-general")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-error-tracking")

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {
                "enabled_skills": ["signals-scout-general"],
                "enabled_interval_minutes": 720,
            },
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        await _run_activity()

    rows = await database_sync_to_async(
        lambda: {
            c.skill_name: (c.enabled, c.run_interval_minutes)
            for c in SignalScoutConfig.all_teams.filter(team_id=ateam.id)
        }
    )()
    assert rows["signals-scout-general"] == (True, 720)
    # Disabled, but already on the flag cadence — so enabling it later doesn't fall back to the
    # 1440 model default.
    assert rows["signals-scout-error-tracking"] == (False, 720)


# ── Operational scouts (scout-role: operational) ──────────────────────────────────

# Read from disk by the harness, so a rename here is a real fleet rename, not a fixture choice.
_OPERATIONAL_SCOUT = "signals-scout-inbox-validation"


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_operational_scout_seeds_enabled_and_exempt_outside_the_allowlist(ateam):
    # The allowlist decides what a project spends watching its own product, and the harness
    # watching itself is not that.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-general")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-error-tracking")
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"enabled_skills": ["signals-scout-general"]},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        await _run_activity()

    rows = await database_sync_to_async(
        lambda: {
            c.skill_name: (c.enabled, c.auto_pause_exempt) for c in SignalScoutConfig.all_teams.filter(team_id=ateam.id)
        }
    )()
    assert rows[_OPERATIONAL_SCOUT] == (True, True)
    assert rows["signals-scout-general"] == (True, False)
    assert rows["signals-scout-error-tracking"] == (False, False)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_operational_scout_seeds_enabled_past_the_enabled_cap(ateam):
    # A full fleet must not silence the follow-up check.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-existing")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-existing", enabled=True)
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-fresh")
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)

    with patch("products.signals.backend.scout_harness.team_limits.MAX_ENABLED_SCOUTS_PER_TEAM", 1):
        await _run_activity()

    rows = await database_sync_to_async(
        lambda: {c.skill_name: c.enabled for c in SignalScoutConfig.all_teams.filter(team_id=ateam.id)}
    )()
    assert rows[_OPERATIONAL_SCOUT] is True
    assert rows["signals-scout-fresh"] is False


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_withheld_operational_scout_is_still_held_back(ateam):
    # An unreleased scout must not let itself out by declaring what it is.
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"withheld_skills": [_OPERATIONAL_SCOUT]},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    exists = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.filter(team_id=ateam.id, skill_name=_OPERATIONAL_SCOUT).exists()
    )()
    assert exists is False
    assert [p.skill_name for p in planned] == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,pause_reason",
    [
        (SignalScoutConfig.Status.PENDING_PAUSE, SignalScoutConfig.PauseReason.NO_OUTPUT),
        (SignalScoutConfig.Status.PAUSED_BY_SYSTEM, SignalScoutConfig.PauseReason.IGNORED),
    ],
)
def test_reconcile_resumes_an_operational_scout_the_sweep_silenced(status, pause_reason):
    # The seed posture is forward-only, so a row that predates the role recovers only here.
    org = Organization.objects.create(name="op-sweep-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="op-sweep-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, _OPERATIONAL_SCOUT)
        _create_config(team, _OPERATIONAL_SCOUT, status=status, pause_reason=pause_reason)

        register_missing_configs(team.id)

        config = SignalScoutConfig.all_teams.get(team_id=team.id, skill_name=_OPERATIONAL_SCOUT)
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.enabled is True
        assert config.pause_reason is None
        assert config.auto_pause_exempt is True


@pytest.mark.django_db
def test_reconcile_resumes_an_operational_scout_seeded_disabled():
    # An `enabled=False` create is stored as `paused_by_user`, so the reconcile has to tell an
    # untouched seed apart from a person switching the scout off.
    org = Organization.objects.create(name="op-seeded-off-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="op-seeded-off-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, _OPERATIONAL_SCOUT)
        seeded_off = _create_config(team, _OPERATIONAL_SCOUT, enabled=False)
        assert seeded_off.status == SignalScoutConfig.Status.PAUSED_BY_USER
        assert seeded_off.status_changed_at is None

        register_missing_configs(team.id)

        config = SignalScoutConfig.all_teams.get(team_id=team.id, skill_name=_OPERATIONAL_SCOUT)
        assert config.enabled is True
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.auto_pause_exempt is True


@pytest.mark.django_db
@pytest.mark.parametrize("explicit_exemption", [None, False, True])
def test_role_change_preserves_only_user_exemptions(tmp_path: Path, explicit_exemption: bool | None) -> None:
    org = Organization.objects.create(name="role-change-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="role-change-team")
    skill_dir = tmp_path / _OPERATIONAL_SCOUT
    skill_dir.mkdir()
    skill_file = skill_dir / "SKILL.md"
    frontmatter = f"---\nname: {_OPERATIONAL_SCOUT}\ndescription: test scout\nscout-role: {{role}}\n---\nBody\n"
    try:
        with team_scope(team.id, canonical=True), patch.object(lazy_seed, "_SKILLS_DIR", tmp_path):
            lazy_seed.reset_canonical_caches()
            skill_file.write_text(frontmatter.format(role="operational"))
            sync_canonical_skills(team)
            register_missing_configs(team.id)
            config = SignalScoutConfig.objects.get(team=team, skill_name=_OPERATIONAL_SCOUT)
            assert config.auto_pause_exempt is True

            if explicit_exemption is not None:
                serializer = SignalScoutConfigUpdateSerializer(
                    config, data={"auto_pause_exempt": explicit_exemption}, partial=True
                )
                assert serializer.is_valid(), serializer.errors
                serializer.save()

            skill_file.write_text(frontmatter.format(role="specialist"))
            lazy_seed.reset_canonical_caches()
            sync_canonical_skills(team)
            register_missing_configs(team.id)

            config.refresh_from_db()
            assert config.auto_pause_exempt is (explicit_exemption is True)
            assert config.enabled is True
    finally:
        lazy_seed.reset_canonical_caches()


@pytest.mark.django_db
def test_reconcile_leaves_a_human_pause_alone():
    # The recorded transition is what separates this from the seed's own `paused_by_user` row.
    org = Organization.objects.create(name="op-human-off-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="op-human-off-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, _OPERATIONAL_SCOUT)
        config = _create_config(team, _OPERATIONAL_SCOUT, enabled=False)
        SignalScoutConfig.all_teams.filter(pk=config.pk).update(status_changed_at=timezone.now())

        register_missing_configs(team.id)

        config.refresh_from_db()
        assert config.enabled is False
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_USER
        # Still exempted: the sweep must not re-warn it if the person turns it back on.
        assert config.auto_pause_exempt is True


@pytest.mark.django_db
def test_reconcile_leaves_a_failure_pause_alone():
    # The failure breaker owns this pause, and resuming it would spend runs on a scout that
    # cannot finish one.
    org = Organization.objects.create(name="op-failing-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="op-failing-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, _OPERATIONAL_SCOUT)
        _create_config(
            team,
            _OPERATIONAL_SCOUT,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
        )

        register_missing_configs(team.id)

        config = SignalScoutConfig.all_teams.get(team_id=team.id, skill_name=_OPERATIONAL_SCOUT)
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert config.pause_reason == SignalScoutConfig.PauseReason.REPEATED_FAILURES


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_tick_resumes_an_operational_scout_seeded_disabled(ateam):
    # The wildcard path skips the seed, and a team whose only scout sits disabled has no enabled
    # config, so without the targeted reconcile this row stays off for good.
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)
    await database_sync_to_async(_create_config)(ateam, _OPERATIONAL_SCOUT, enabled=False)

    with patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"]}):
        planned = await _run_activity()

    config = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.get(team_id=ateam.id, skill_name=_OPERATIONAL_SCOUT)
    )()
    assert config.status == SignalScoutConfig.Status.ACTIVE
    assert config.auto_pause_exempt is True
    assert any(p.team_id == ateam.id and p.skill_name == _OPERATIONAL_SCOUT for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
@pytest.mark.parametrize(
    "config_kwargs,human_pause,withheld,expected_status",
    [
        ({"enabled": False}, True, False, SignalScoutConfig.Status.PAUSED_BY_USER),
        (
            {
                "status": SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                "pause_reason": SignalScoutConfig.PauseReason.REPEATED_FAILURES,
            },
            False,
            False,
            SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
        ),
        ({"enabled": False}, False, True, SignalScoutConfig.Status.PAUSED_BY_USER),
    ],
    ids=["human_pause", "breaker_pause", "withheld"],
)
async def test_wildcard_tick_leaves_pauses_it_does_not_own(
    ateam, config_kwargs, human_pause, withheld, expected_status
):
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)
    config = await database_sync_to_async(_create_config)(ateam, _OPERATIONAL_SCOUT, **config_kwargs)
    if human_pause:
        await database_sync_to_async(SignalScoutConfig.all_teams.filter(pk=config.pk).update)(
            status_changed_at=timezone.now()
        )
    payload: dict[str, Any] = {"guaranteed_team_ids": ["*"]}
    if withheld:
        payload["default_team_config"] = {"withheld_skills": [_OPERATIONAL_SCOUT]}

    with patch(_PAYLOAD_PATH, return_value=payload):
        await _run_activity()

    await database_sync_to_async(config.refresh_from_db)()
    assert config.status == expected_status
    assert config.auto_pause_exempt is not withheld


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.flag_off
async def test_wildcard_tick_skips_the_reconcile_when_nothing_needs_it(ateam):
    await database_sync_to_async(_create_skill)(ateam, _OPERATIONAL_SCOUT)
    await database_sync_to_async(_create_config)(
        ateam, _OPERATIONAL_SCOUT, enabled=True, auto_pause_exempt=True, auto_pause_exempt_by_role=True
    )

    with (
        patch(_PAYLOAD_PATH, return_value={"guaranteed_team_ids": ["*"]}),
        patch("products.signals.backend.temporal.agentic.scout_coordinator.reconcile_operational_configs") as reconcile,
    ):
        planned = await _run_activity()

    assert all(call.args[0] != ateam.id for call in reconcile.call_args_list)
    assert any(p.team_id == ateam.id and p.skill_name == _OPERATIONAL_SCOUT for p in planned)


@pytest.mark.django_db
def test_a_teams_own_scout_sharing_an_operational_name_gets_no_exemption():
    # A hand-authored skill must not inherit a posture that skips the harness's controls.
    org = Organization.objects.create(name="op-lookalike-org", is_ai_data_processing_approved=True)
    team = Team.objects.create(organization=org, name="op-lookalike-team")
    with team_scope(team.id, canonical=True):
        _create_skill(team, _OPERATIONAL_SCOUT, seeded=False)

        register_missing_configs(team.id)

        config = SignalScoutConfig.all_teams.get(team_id=team.id, skill_name=_OPERATIONAL_SCOUT)
        assert config.auto_pause_exempt is False


# ── Per-scout holdback denylist (withheld_skills) ─────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_withheld_scout_not_seeded_or_planned(ateam):
    # A scout on the fleet-wide `withheld_skills` default is never seeded a config and never
    # planned for a non-allowlisted team — the hard holdback. general is unaffected.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-general")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-error-tracking")

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    seeded = await database_sync_to_async(
        lambda: set(SignalScoutConfig.all_teams.filter(team_id=ateam.id).values_list("skill_name", flat=True))
    )()
    assert "signals-scout-error-tracking" not in seeded
    assert "signals-scout-general" in seeded
    assert {p.skill_name for p in planned if p.team_id == ateam.id} == {"signals-scout-general"}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_withheld_scout_not_planned_even_when_config_enabled(ateam):
    # Belt-and-suspenders: a team that already has the scout enabled (e.g. previously allowed, or
    # self-enabled) still doesn't dispatch it once withheld — the dispatch gate, not just seeding.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-error-tracking")
    await database_sync_to_async(_create_config)(ateam, "signals-scout-error-tracking", enabled=True)

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    assert all(p.skill_name != "signals-scout-error-tracking" for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_team_override_releases_withheld_scout(ateam):
    # The dogfood case: error-tracking is withheld fleet-wide, but this team's `team_configs`
    # override sets `withheld_skills: []`, so the scout seeds, enables, and plans for it.
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-error-tracking")

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]},
            "team_configs": {str(ateam.id): {"withheld_skills": []}},
        }

    with patch(_PAYLOAD_PATH, side_effect=_payload):
        planned = await _run_activity()

    config = await database_sync_to_async(
        lambda: SignalScoutConfig.all_teams.get(team_id=ateam.id, skill_name="signals-scout-error-tracking")
    )()
    assert config.enabled is True
    assert {p.skill_name for p in planned if p.team_id == ateam.id} == {"signals-scout-error-tracking"}


_RELEASE_FLAG = "signals-scout-dreaming-release"


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("runs_another_scout", [True, False])
async def test_withheld_release_experiment_exposes_each_project_once_as_enrollment_rises(ateam, runs_another_scout):
    if runs_another_scout:
        await database_sync_to_async(_create_skill)(ateam, "signals-scout-general")
    await database_sync_to_async(_create_skill)(ateam, _DREAMING)
    bucket = withheld_release_enrollment_bucket(ateam.id, _RELEASE_FLAG)
    enrollment = {"percent": bucket}

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {
                "withheld_skills": [_DREAMING],
                "withheld_release_experiments": {
                    _DREAMING: {"flag_key": _RELEASE_FLAG, "enrollment_percent": enrollment["percent"]}
                },
            },
        }

    sent: list[dict] = []
    with (
        patch(_PAYLOAD_PATH, side_effect=_payload),
        patch(
            "products.signals.backend.scout_harness.withheld_release_exposure.ph_background_capture",
            return_value=lambda **kwargs: sent.append(kwargs),
        ),
    ):
        await _run_activity()
        assert [e for e in sent if e["distinct_id"] == str(ateam.uuid)] == []
        for percent in (bucket + 1, 100):
            enrollment["percent"] = percent
            await _run_activity()

    exposures = [e for e in sent if e["distinct_id"] == str(ateam.uuid)]
    if not runs_another_scout:
        assert exposures == []
        return
    variant = withheld_release_arms(ateam.id, {}, _payload()["default_team_config"])[0].variant
    assert len(exposures) == 1
    assert exposures[0]["event"] == "$experiment_exposure"
    assert exposures[0]["groups"]["project"] == str(ateam.uuid)
    assert exposures[0]["properties"] == {
        "$feature_flag": _RELEASE_FLAG,
        "$feature_flag_response": variant,
        f"$feature/{_RELEASE_FLAG}": variant,
        "skill_name": _DREAMING,
        "enrollment_bucket": bucket,
        "enrollment_percent": bucket + 1,
        "region": get_instance_region(),
    }


_ET = "signals-scout-error-tracking"


def _experiments(dreaming: object = 50, error_tracking: object = 50) -> dict:
    return {
        _DREAMING: {"flag_key": _RELEASE_FLAG, "enrollment_percent": dreaming},
        _ET: {"flag_key": "et", "enrollment_percent": error_tracking},
    }


_EXPERIMENT_CFG = {"withheld_skills": [_DREAMING, _ET], "withheld_release_experiments": _experiments()}


@pytest.mark.parametrize(
    "team_configs,default_cfg,expected",
    [
        # team 7: enrollment bucket 29 and control for dreaming, 6 and test for error tracking
        ({}, _EXPERIMENT_CFG, [(_DREAMING, "control", 29), (_ET, "test", 6)]),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(29, 6)}, []),
        (
            {},
            {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(30, 7)},
            [(_DREAMING, "control", 29), (_ET, "test", 6)],
        ),
        (
            {},
            {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(100, 100)},
            [(_DREAMING, "control", 29), (_ET, "test", 6)],
        ),
        # a project the rollout released before the experiment is outside it (error tracking bucket 17)
        ({}, {**_EXPERIMENT_CFG, "withheld_release_rollout": {_ET: 18}}, [(_DREAMING, "control", 29)]),
        (
            {},
            {**_EXPERIMENT_CFG, "withheld_release_rollout": {_ET: 17}},
            [(_DREAMING, "control", 29), (_ET, "test", 6)],
        ),
        # a team's own list is a choice, not an assignment, in either direction
        ({7: {"withheld_skills": []}}, _EXPERIMENT_CFG, []),
        ({7: {"withheld_skills": [_DREAMING]}}, _EXPERIMENT_CFG, []),
        # not withheld by the fleet, or no usable experiment entry
        ({}, {**_EXPERIMENT_CFG, "withheld_skills": [_ET]}, [(_ET, "test", 6)]),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": {}}, []),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": {_DREAMING: _RELEASE_FLAG, _ET: "et"}}, []),
        (
            {},
            {**_EXPERIMENT_CFG, "withheld_release_experiments": {_ET: {"flag_key": "", "enrollment_percent": 50}}},
            [],
        ),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": {_ET: {"enrollment_percent": 50}}}, []),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": {_ET: {"flag_key": "et"}}}, []),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments("50", 101)}, []),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(True, 50.0)}, []),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": [_DREAMING]}, []),
    ],
)
def test_withheld_release_arms(team_configs, default_cfg, expected):
    arms = withheld_release_arms(7, team_configs, default_cfg)
    assert [(a.skill_name, a.variant, a.enrollment_bucket) for a in arms] == expected


def test_withheld_release_enrollment_widens_without_moving_a_project_between_variants():
    team_ids = range(1, 2001)
    variants_by_percent: dict[int, dict[int, str]] = {}
    for percent in (0, 10, 25, 50, 100):
        default_cfg = {
            "withheld_skills": [_DREAMING],
            "withheld_release_rollout": {_DREAMING: 5},
            "withheld_release_experiments": {_DREAMING: {"flag_key": _RELEASE_FLAG, "enrollment_percent": percent}},
        }
        variants: dict[int, str] = {}
        for team_id in team_ids:
            arms = withheld_release_arms(team_id, {}, default_cfg)
            released_before = withheld_release_bucket(team_id, _DREAMING) < 5
            released = _DREAMING not in _resolve_withheld_skills(team_id, {}, default_cfg)
            assert released == (released_before or [a.variant for a in arms] == ["test"])
            if released_before:
                assert arms == []
            if arms:
                variants[team_id] = arms[0].variant
        variants_by_percent[percent] = variants

    assert variants_by_percent[0] == {}
    percents = sorted(variants_by_percent)
    for narrow, wide in zip(percents, percents[1:]):
        assert variants_by_percent[narrow].items() < variants_by_percent[wide].items()
    everyone = variants_by_percent[100]
    assert len(everyone) == sum(withheld_release_bucket(t, _DREAMING) >= 5 for t in team_ids)
    assert 0.45 < list(everyone.values()).count("test") / len(everyone) < 0.55


# ── Per-team daily run budget (max_runs_per_day) ──────────────────────────────────


@pytest.mark.parametrize(
    "team_configs,default_cfg,expected",
    [
        ({}, {}, None),  # nothing set → unbounded (only the per-tick cap binds)
        ({}, {"max_runs_per_day": 3}, 3),  # fleet default binds
        ({7: {"max_runs_per_day": 10}}, {"max_runs_per_day": 3}, 10),  # per-team override wins
        ({7: {"max_runs_per_day": "nope"}}, {"max_runs_per_day": 3}, 3),  # malformed team → fleet default
        ({}, {"max_runs_per_day": 0}, None),  # non-positive → falls through to the constant (None)
        ({}, {"max_runs_per_day": True}, None),  # bool rejected
    ],
)
def test_resolve_max_runs_per_day(team_configs, default_cfg, expected):
    assert _resolve_max_runs_per_day(7, team_configs, default_cfg) == expected


@pytest.mark.parametrize(
    "team_configs,default_cfg,expected",
    [
        ({}, {}, set()),  # nothing set → nothing withheld
        ({}, {"withheld_skills": ["signals-scout-error-tracking"]}, {"signals-scout-error-tracking"}),  # fleet default
        # per-team override REPLACES the default list (here: release the full fleet to a dogfooder)
        ({7: {"withheld_skills": []}}, {"withheld_skills": ["signals-scout-error-tracking"]}, set()),
        # per-team override can withhold a different scout than the default
        (
            {7: {"withheld_skills": ["signals-scout-logs"]}},
            {"withheld_skills": ["signals-scout-error-tracking"]},
            {"signals-scout-logs"},
        ),
        # malformed team value (not a list of strings) falls through to the fleet default
        (
            {7: {"withheld_skills": "nope"}},
            {"withheld_skills": ["signals-scout-error-tracking"]},
            {"signals-scout-error-tracking"},
        ),
        (
            {7: {"withheld_skills": [1, 2]}},
            {"withheld_skills": ["signals-scout-error-tracking"]},
            {"signals-scout-error-tracking"},
        ),
        # team 7 buckets: 75 for dreaming, 17 for error tracking
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 76}}, set()),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 75}}, {_DREAMING}),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 0}}, {_DREAMING}),
        (
            {},
            {
                "withheld_skills": [_DREAMING, "signals-scout-error-tracking"],
                "withheld_release_rollout": {"signals-scout-error-tracking": 18},
            },
            {_DREAMING},
        ),
        # a team's own list beats the rollout in both directions
        ({7: {"withheld_skills": [_DREAMING]}}, {"withheld_release_rollout": {_DREAMING: 100}}, {_DREAMING}),
        (
            {7: {"withheld_skills": [_DREAMING]}},
            {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 100}},
            {_DREAMING},
        ),
        ({7: {"withheld_skills": []}}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {}}, set()),
        # an enrolled test project is released, an enrolled control project is not (see _EXPERIMENT_CFG)
        ({}, _EXPERIMENT_CFG, {_DREAMING}),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(100, 6)}, {_DREAMING, _ET}),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": _experiments(0, 0)}, {_DREAMING, _ET}),
        ({}, {**_EXPERIMENT_CFG, "withheld_release_experiments": {_ET: "et"}}, {_DREAMING, _ET}),
        ({7: {"withheld_skills": [_ET]}}, _EXPERIMENT_CFG, {_ET}),
        # malformed rollout reads as 0
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": "nope"}, {_DREAMING}),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": [_DREAMING]}, {_DREAMING}),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: "100"}}, {_DREAMING}),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 99.9}}, {_DREAMING}),
        ({}, {"withheld_skills": [_DREAMING], "withheld_release_rollout": {_DREAMING: 500}}, {_DREAMING}),
    ],
)
def test_resolve_withheld_skills(team_configs, default_cfg, expected):
    assert _resolve_withheld_skills(7, team_configs, default_cfg) == expected


@pytest.mark.flag_off
def test_withheld_release_rollout_widens_monotonically_on_the_request_path():
    team_ids = range(1, 401)
    released: dict[int, set[int]] = {}
    for percent in (0, 5, 25, 100):
        payload = {
            "default_team_config": {
                "withheld_skills": [_DREAMING],
                "withheld_release_rollout": {_DREAMING: percent},
            }
        }
        with patch(_PAYLOAD_PATH, return_value=payload):
            released[percent] = {t for t in team_ids if _DREAMING not in withheld_skills_for_team(t)}
            for team_id in (1, 2, 3):
                assert resolve_sync_seed_inputs(team_id)[1] == withheld_skills_for_team(team_id)

    assert released[0] == set()
    assert set() < released[5] < released[25] < released[100] == set(team_ids)


@pytest.mark.parametrize(
    "team_configs,default_cfg,expected",
    [
        ({}, {}, True),  # nothing set → on ("just works" for every enrolled team)
        ({}, {"github_read_access": False}, False),  # fleet-wide kill switch
        ({7: {"github_read_access": False}}, {}, False),  # per-team revoke
        # per-team explicit True wins over a fleet-wide revoke (re-grant one team without a deploy)
        ({7: {"github_read_access": True}}, {"github_read_access": False}, True),
        # only literal booleans are honored — a non-bool must never flip the posture either way
        ({7: {"github_read_access": "false"}}, {}, True),
        ({7: {"github_read_access": 0}}, {"github_read_access": False}, False),
    ],
)
def test_resolve_github_read_access(team_configs, default_cfg, expected):
    assert _resolve_github_read_access(7, team_configs, default_cfg) is expected


def _due_run(team_id: int, skill_name: str, overdue_s: float) -> _DueRun:
    return _DueRun(overdue_s=overdue_s, config_pk=skill_name, team_id=team_id, skill_name=skill_name)


@pytest.mark.parametrize(
    "default_cfg,runs_today,due_skills,expected",
    [
        # Budget 3, 2 already run today → 1 slot left, so only the most-overdue dispatches (the
        # per-tick cap of 50 is nowhere near binding).
        (
            {"max_runs_per_day": 3},
            {7: 2},
            [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)],
            ["signals-scout-most"],
        ),
        # Budget fully spent → 0 runs this tick; the empty team must not crash the round-robin.
        ({"max_runs_per_day": 3}, {7: 3}, [("signals-scout-most", 10)], []),
        # Pre-existing over-run (runs_today > budget) → still 0, no negative cap.
        ({"max_runs_per_day": 3}, {7: 5}, [("signals-scout-most", 10)], []),
        # No daily budget set → historical behaviour: every due run (within the per-tick cap) goes.
        ({}, {7: 999}, [("signals-scout-a", 1), ("signals-scout-b", 2)], ["signals-scout-a", "signals-scout-b"]),
    ],
)
def test_daily_budget_allocation(default_cfg, runs_today, due_skills, expected):
    due = [_due_run(7, name, hours * 3600) for name, hours in due_skills]
    selected = _allocate_tick_budget(due, {}, default_cfg, runs_today)
    assert sorted(d.skill_name for d in selected) == sorted(expected)


@pytest.mark.parametrize(
    "default_cfg,runs_today,global_cap,due_count,expected",
    [
        ({"max_runs_per_tick": 1}, {}, None, 3, ("per_tick", 1, 2, 0)),
        # Daily headroom 1 is tighter than the per-tick cap 2, so the daily budget is what binds.
        ({"max_runs_per_tick": 2, "max_runs_per_day": 3}, {7: 2}, None, 3, ("per_day", 1, 2, 0)),
        # A spent budget still reads as the daily cap, not the per-tick cap.
        ({"max_runs_per_day": 3}, {7: 3}, None, 2, ("per_day", 0, 2, 0)),
        ({}, {}, 1, 3, ("global", 1, 2, 2)),
        ({}, {}, None, 2, (None, 2, 0, 0)),
    ],
)
def test_capacity_telemetry_names_the_binding_cap(default_cfg, runs_today, global_cap, due_count, expected):
    due = [_due_run(7, f"signals-scout-{i}", i * 3600) for i in range(due_count)]
    selected = _allocate_tick_budget(due, {}, default_cfg, runs_today, global_cap)

    fleet, (project,) = _tick_capacity_properties(due, selected, {}, default_cfg, runs_today, global_cap, {7: 4})

    assert (
        project["deferred_reason"],
        project["dispatched"],
        project["deferred"],
        fleet["deferred_global"],
    ) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_daily_budget_bounds_dispatch_end_to_end(ateam):
    # End-to-end through the activity: fleet daily budget 2, team already ran once today (the
    # trailing-24h count is stubbed to 1) → only 1 slot left, so the single most-overdue scout
    # dispatches regardless of the per-tick cap.
    now = timezone.now()
    for name, hours in [("signals-scout-most", 10), ("signals-scout-mid", 5), ("signals-scout-least", 2)]:
        await database_sync_to_async(_create_skill)(ateam, name)
        await database_sync_to_async(_create_config)(
            ateam, name, enabled=True, run_interval_minutes=60, last_run_at=now - timedelta(hours=hours)
        )

    def _payload(*_a, **_k):
        return {
            "guaranteed_team_ids": [int(t) for t in _FLAGGED_TEAM_IDS],
            "default_team_config": {"max_runs_per_day": 2},
        }

    with (
        patch(_PAYLOAD_PATH, side_effect=_payload),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator._runs_today_by_team",
            return_value={ateam.id: 1},
        ),
    ):
        planned = await _run_activity()

    assert [p.skill_name for p in planned] == ["signals-scout-most"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_planned_runs_sorted_by_team_then_skill(ateam, aother_team):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-zeta")
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-alpha")

    def _seed_other():
        with team_scope(aother_team.id, canonical=True):
            _create_skill(aother_team, "signals-scout-errors")

    await database_sync_to_async(_seed_other)()

    planned = await _run_activity()

    keys = [(p.team_id, p.skill_name) for p in planned]
    assert keys == sorted(keys)
    assert set(keys) == {
        (ateam.id, "signals-scout-alpha"),
        (ateam.id, "signals-scout-zeta"),
        (aother_team.id, "signals-scout-errors"),
    }


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_seed_failure_does_not_abort_tick(ateam):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-existing")

    with patch(
        "products.signals.backend.temporal.agentic.scout_coordinator.sync_canonical_skills",
        side_effect=RuntimeError("simulated seed failure"),
    ):
        planned = await _run_activity()

    assert any(p.team_id == ateam.id and p.skill_name == "signals-scout-existing" for p in planned)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_team_deleted_during_the_tick_is_skipped(ateam, aother_team):
    await database_sync_to_async(_create_skill)(ateam, "signals-scout-gone")

    def _seed_other():
        with team_scope(aother_team.id, canonical=True):
            _create_skill(aother_team, "signals-scout-kept")

    await database_sync_to_async(_seed_other)()
    real_register = register_missing_configs

    def _register(team_id, *args, **kwargs):
        if team_id == ateam.id:
            raise TeamScopeError(f"Team {team_id} not found on default DB")
        return real_register(team_id, *args, **kwargs)

    with patch(
        "products.signals.backend.temporal.agentic.scout_coordinator.register_missing_configs", side_effect=_register
    ):
        planned = await _run_activity()

    assert {(p.team_id, p.skill_name) for p in planned} == {(aother_team.id, "signals-scout-kept")}


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.real_canonical_sync
async def test_enrolled_team_registers_and_runs_canonical_fleet(ateam):
    # Enrolling a team seeds the canonical fleet; the coordinator then auto-registers a
    # config per seeded skill and dispatches the due ones.
    await database_sync_to_async(sync_canonical_skills)(ateam)
    seeded = await database_sync_to_async(
        lambda: set(
            LLMSkill.objects.filter(team=ateam, name__startswith="signals-scout-")
            .exclude(name__in=SYSTEM_SCOUT_NAMES)
            .values_list("name", flat=True)
        )
    )()
    assert seeded

    planned = await _run_activity()

    config_names = await database_sync_to_async(
        lambda: set(SignalScoutConfig.all_teams.filter(team=ateam).values_list("skill_name", flat=True))
    )()
    assert config_names == seeded
    assert config_names.isdisjoint(SYSTEM_SCOUT_NAMES)
    assert {p.skill_name for p in planned} == seeded


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.real_canonical_sync
async def test_payload_enrolled_unseeded_team_is_seeded_by_tick(ateam):
    # The flag-driven path with no manual seed: ateam is enrolled via the payload (autouse
    # fixture) but has no scout skills yet. The tick itself must seed the canonical fleet,
    # register configs, and dispatch — proving an operator only edits the flag payload.
    pre_seeded = await database_sync_to_async(
        lambda: LLMSkill.objects.filter(team=ateam, name__startswith="signals-scout-").exists()
    )()
    assert pre_seeded is False

    planned = await _run_activity()

    config_names = await database_sync_to_async(
        lambda: set(SignalScoutConfig.all_teams.filter(team=ateam).values_list("skill_name", flat=True))
    )()
    assert config_names  # fleet seeded + configs auto-registered by the tick
    assert {p.skill_name for p in planned} == config_names


# ── Workflow-level dispatch ─────────────────────────────────────────────────────
#
# The coordinator dispatches children fire-and-forget via `start_child_workflow` with
# `ParentClosePolicy.ABANDON`. We patch the activity + `start_child_workflow` and assert
# dispatch counts (started vs already-running skip), not completion outcomes.


def _fake_info(workflow_id: str = "tick-1"):
    return type("Info", (), {"workflow_id": workflow_id, "start_time": _TICK_STARTED_AT})()


# `workflow.patched` reads the workflow runtime, which a direct `run()` does not have. True is the
# live path; False is what an in-flight coordinator replaying a pre-patch history takes.
def _patch_check_gate(enabled: bool = True):
    return patch(
        "products.signals.backend.temporal.agentic.scout_coordinator.workflow.patched",
        return_value=enabled,
    )


@pytest.mark.asyncio
async def test_workflow_returns_zero_counts_when_no_planned_runs():
    coordinator = SignalsScoutCoordinatorWorkflow()

    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            new_callable=AsyncMock,
            return_value=FetchEnabledRunsOutput(planned_runs=[]),
        ),
    ):
        output = await coordinator.run(CoordinatorWorkflowInput())

    assert output == CoordinatorWorkflowOutput(0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate_open,expected_activities",
    [
        (
            True,
            [
                run_due_signal_report_checks_activity,
                fetch_enabled_signals_scout_runs_activity,
                drain_pending_workflow_triggers_activity,
            ],
        ),
        (False, [fetch_enabled_signals_scout_runs_activity]),
    ],
)
async def test_report_checks_and_the_trigger_drain_run_only_on_the_patched_path(gate_open, expected_activities):
    # An in-flight coordinator replays its recorded history through the closed gate. Commanding the
    # new activity there fails that replay with a non-determinism error, which under
    # `ScheduleOverlapPolicy.SKIP` starves every later tick.
    executed: list[Any] = []

    async def fake_execute_activity(activity, *args, **kwargs):
        executed.append(activity)
        return FetchEnabledRunsOutput(planned_runs=[])

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(gate_open),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
    ):
        await coordinator.run(CoordinatorWorkflowInput())

    assert executed == expected_activities


@pytest.mark.asyncio
@pytest.mark.parametrize("drain_fails", [False, True])
async def test_workflow_dispatches_children_fire_and_forget(drain_fails):
    # `dispatch_smear_seconds` left at its default, which is also what an in-flight coordinator
    # replaying a pre-smear history decodes it to: one batch, one stamp, no timers, original
    # order. That default is the whole replay gate — a non-zero one would fail those replays,
    # and a wedged coordinator starves every later tick under `ScheduleOverlapPolicy.SKIP`.
    planned = [
        PlannedRun(team_id=1, skill_name="signals-scout-a"),
        PlannedRun(team_id=1, skill_name="signals-scout-b"),
        PlannedRun(team_id=2, skill_name="signals-scout-c", pending_trigger_ids=("trigger-1", "trigger-2")),
    ]

    # Second dispatch raises WorkflowAlreadyStartedError → counted as skipped, others as started.
    dispatch_outcomes: list[BaseException | None] = [
        None,
        WorkflowAlreadyStartedError("dup", "signals-scout-run-1-signals-scout-b-tick-1-1"),
        None,
    ]
    dispatch_calls: list[tuple[int, str, tuple[str, ...]]] = []
    stamp_calls: list[StampDispatchedRunsInput] = []

    async def fake_start_child(_workflow_run, run_input, **kwargs):
        idx = len(dispatch_calls)
        dispatch_calls.append((run_input.team_id, run_input.skill_name, run_input.pending_trigger_ids))
        outcome = dispatch_outcomes[idx]
        if isinstance(outcome, BaseException):
            raise outcome
        return AsyncMock()

    async def fake_execute_activity(activity, activity_input, **kwargs):
        if activity is stamp_dispatched_signals_scout_runs_activity:
            stamp_calls.append(activity_input)
            return None
        if activity is drain_pending_workflow_triggers_activity and drain_fails:
            raise ActivityError(
                "Drain timed out",
                scheduled_event_id=1,
                started_event_id=2,
                identity="worker",
                activity_type="drain_pending_workflow_triggers_activity",
                activity_id="drain",
                retry_state=None,
            )
        return FetchEnabledRunsOutput(planned_runs=planned)

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.info",
            return_value=_fake_info(),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.logger",
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.start_child_workflow",
            side_effect=fake_start_child,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.sleep",
            new_callable=AsyncMock,
        ) as sleep_mock,
    ):
        output = await coordinator.run(CoordinatorWorkflowInput())

    assert output.planned_count == 3
    assert output.started_count == 2
    assert output.skipped_count == 1
    # Queued workflow fires ride on the scheduled run, which claims them when it starts.
    assert dispatch_calls == [
        (1, "signals-scout-a", ()),
        (1, "signals-scout-b", ()),
        (2, "signals-scout-c", ("trigger-1", "trigger-2")),
    ]
    sleep_mock.assert_not_awaited()
    assert [call.dispatched_runs for call in stamp_calls] == [planned]


@pytest.mark.asyncio
async def test_smeared_fan_out_paces_batches_and_stamps_each_one():
    # Catches the fan-out reverting to a single burst, a batching bug dropping or double-dispatching
    # a scout, and a batch left unstamped before the coordinator sleeps — the last one re-runs those
    # scouts next tick, which is the crash window per-batch stamping exists to keep small.
    planned = [PlannedRun(team_id=team_id, skill_name=f"signals-scout-{team_id}") for team_id in range(9)]
    smear_seconds = 3 * DISPATCH_BATCH_INTERVAL_SECONDS

    events: list[tuple[str, Any]] = []

    async def fake_start_child(_workflow_run, run_input, **kwargs):
        events.append(("start", run_input.team_id))
        return AsyncMock()

    async def fake_execute_activity(activity, activity_input, **kwargs):
        if activity is stamp_dispatched_signals_scout_runs_activity:
            events.append(("stamp", activity_input))
            return None
        return FetchEnabledRunsOutput(planned_runs=planned, dispatch_smear_seconds=smear_seconds)

    async def fake_sleep(duration):
        events.append(("sleep", duration))

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.info",
            return_value=_fake_info(),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.now",
            return_value=_TICK_STARTED_AT,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.start_child_workflow",
            side_effect=fake_start_child,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.sleep",
            side_effect=fake_sleep,
        ),
    ):
        output = await coordinator.run(CoordinatorWorkflowInput())

    assert output == CoordinatorWorkflowOutput(planned_count=9, started_count=9, skipped_count=0)

    stamps = [payload for kind, payload in events if kind == "stamp"]
    assert len(stamps) == 3
    # Every planned run dispatched exactly once, and every dispatched run stamped.
    assert sorted(run.team_id for stamp in stamps for run in stamp.dispatched_runs) == list(range(9))
    assert [kind for kind, _ in events].count("start") == 9
    # The tick's own start time, not the moment each batch ran: a batch stamped minutes late
    # would re-anchor its scouts and could skip a cron scout's next occurrence.
    assert {stamp.dispatched_at for stamp in stamps} == {_TICK_STARTED_AT}

    kinds = [kind for kind, _ in events]
    assert kinds.count("sleep") == 2, "a sleep between batches, and none after the last"
    # Each batch is fully stamped before the coordinator sleeps on it.
    for index, kind in enumerate(kinds):
        if kind == "sleep":
            assert kinds[index - 1] == "stamp"


@pytest.mark.asyncio
async def test_smeared_fan_out_stops_sleeping_once_the_window_is_spent():
    # A tick that burns its window on slow activities must dispatch the remainder back to back
    # rather than run past the tick, where `ScheduleOverlapPolicy.SKIP` would drop the next one.
    planned = [PlannedRun(team_id=team_id, skill_name=f"signals-scout-{team_id}") for team_id in range(9)]
    smear_seconds = 3 * DISPATCH_BATCH_INTERVAL_SECONDS
    sleeps: list[timedelta] = []

    async def fake_execute_activity(activity, activity_input, **kwargs):
        if activity is stamp_dispatched_signals_scout_runs_activity:
            return None
        return FetchEnabledRunsOutput(planned_runs=planned, dispatch_smear_seconds=smear_seconds)

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.info",
            return_value=_fake_info(),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.now",
            return_value=_TICK_STARTED_AT + timedelta(seconds=smear_seconds),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.start_child_workflow",
            new_callable=AsyncMock,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.sleep",
            side_effect=lambda duration: sleeps.append(duration),
        ),
    ):
        output = await coordinator.run(CoordinatorWorkflowInput())

    assert output.started_count == 9
    assert sleeps == []


@parameterized.expand(
    [
        ("no smear collapses to one batch in planned order", 0, [[0, 1, 2, 3, 4]]),
        ("strided so one team is never confined to one batch", 120, [[0, 2, 4], [1, 3]]),
        ("fewer runs than batches never stretches", 600, [[0], [1], [2], [3], [4]]),
    ]
)
def test_dispatch_batches(_name, smear_seconds, expected_indices):
    planned = [PlannedRun(team_id=team_id, skill_name="signals-scout-a") for team_id in range(5)]

    batches = _dispatch_batches(planned, smear_seconds)

    assert [[idx for idx, _ in batch] for batch in batches] == expected_indices


@pytest.mark.asyncio
async def test_hard_dispatch_error_does_not_stamp():
    # A non-dedupe start_child error must abort before the stamp activity, so the affected
    # configs stay unstamped and re-dispatch next tick instead of being suppressed.
    planned = [PlannedRun(team_id=1, skill_name="signals-scout-a")]
    execute_activity_calls: list[Any] = []

    async def fake_execute_activity(activity, *args, **kwargs):
        execute_activity_calls.append(activity)
        return FetchEnabledRunsOutput(planned_runs=planned)

    async def fake_start_child(_workflow_run, run_input, **kwargs):
        raise RuntimeError("temporal unavailable")

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.info",
            return_value=_fake_info(),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.start_child_workflow",
            side_effect=fake_start_child,
        ),
    ):
        with pytest.raises(RuntimeError, match="temporal unavailable"):
            await coordinator.run(CoordinatorWorkflowInput())

    # Only the report checks, the planning activity, and the drain ran — the stamp activity never executed.
    assert execute_activity_calls == [
        run_due_signal_report_checks_activity,
        fetch_enabled_signals_scout_runs_activity,
        drain_pending_workflow_triggers_activity,
    ]


def test_start_delay_is_stable_bounded_and_scales_with_the_spread():
    pks = [f"00000000-0000-4000-8000-{index:012d}" for index in range(2000)]
    spread = 1500

    delays = [_start_delay_seconds(pk, spread) for pk in pks]

    assert delays == [_start_delay_seconds(pk, spread) for pk in pks]
    assert all(0 <= delay < spread for delay in delays)
    # Roughly uniform: no minute of the window holds a burst.
    per_minute = [0] * (spread // 60)
    for delay in delays:
        per_minute[delay // 60] += 1
    assert max(per_minute) < 3 * len(pks) / len(per_minute)

    # A spread change keeps the order of scouts and moves none by more than the change.
    wider = [_start_delay_seconds(pk, spread + 300) for pk in pks]
    in_old_order = [after for _, after in sorted(zip(delays, wider))]
    assert in_old_order == sorted(in_old_order)
    assert all(0 <= after - before <= 300 for before, after in zip(delays, wider))


@parameterized.expand(
    [
        ("interval scout spreads over the whole window", None, _TICK_STARTED_AT, 1500, 1500),
        ("cron scout spreads over its smaller cap", "0 9 * * *", _TICK_STARTED_AT, 1500, CRON_START_DELAY_CAP_SECONDS),
        ("first run starts at once", None, None, 1500, 0),
        ("no spread starts at once", None, _TICK_STARTED_AT, 0, 0),
    ]
)
def test_config_start_delay_seconds(_name, cron, last_run_at, spread, expected_cap):
    config = SignalScoutConfig(
        pk=_SLOT_TEST_PKS[0], skill_name="signals-scout-a", run_cron_schedule=cron, last_run_at=last_run_at
    )

    delay = _config_start_delay_seconds(config, spread)

    assert delay == _start_delay_seconds(_SLOT_TEST_PKS[0], expected_cap)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_team_id", [None, 3])
async def test_child_start_delay_starts_every_child_at_once_and_stamps_them(fail_team_id):
    # Catches the coordinator falling back to the paced loop when the flag is on, a child started
    # without its delay, and a hard start error leaving the children that did start unstamped,
    # which would dispatch them again next tick while they still sleep.
    planned = [
        PlannedRun(team_id=team_id, skill_name=f"signals-scout-{team_id}", start_delay_seconds=team_id * 60)
        for team_id in range(CHILD_START_CHUNK_SIZE + 5)
    ]
    started_inputs: list[Any] = []
    stamps: list[StampDispatchedRunsInput] = []

    async def fake_start_child(_workflow_run, run_input, **kwargs):
        if run_input.team_id == fail_team_id:
            raise RuntimeError("start failed")
        started_inputs.append(run_input)
        return AsyncMock()

    async def fake_execute_activity(activity, activity_input, **kwargs):
        if activity is stamp_dispatched_signals_scout_runs_activity:
            stamps.append(activity_input)
            return None
        return FetchEnabledRunsOutput(planned_runs=planned, dispatch_smear_seconds=600, child_start_delay=True)

    coordinator = SignalsScoutCoordinatorWorkflow()
    with (
        _patch_check_gate(),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.info",
            return_value=_fake_info(),
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.start_child_workflow",
            side_effect=fake_start_child,
        ),
        patch(
            "products.signals.backend.temporal.agentic.scout_coordinator.workflow.sleep",
            new_callable=AsyncMock,
        ) as sleep_mock,
    ):
        if fail_team_id is None:
            output = await coordinator.run(CoordinatorWorkflowInput())
            assert output == CoordinatorWorkflowOutput(
                planned_count=len(planned), started_count=len(planned), skipped_count=0
            )
        else:
            with pytest.raises(RuntimeError):
                await coordinator.run(CoordinatorWorkflowInput())

    sleep_mock.assert_not_awaited()
    expected = [run for run in planned if run.team_id != fail_team_id]
    assert {(i.team_id, i.start_delay_seconds) for i in started_inputs} == {
        (run.team_id, run.start_delay_seconds) for run in expected
    }
    assert len(stamps) == 1
    assert stamps[0].dispatched_runs == expected
    assert stamps[0].dispatched_at == _TICK_STARTED_AT
