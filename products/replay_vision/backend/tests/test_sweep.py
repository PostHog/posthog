import uuid
import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from asgiref.sync import async_to_sync
from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from posthog.hogql.errors import QueryError, TableAccessDeniedError

from posthog.errors import wrap_clickhouse_query_error
from posthog.models import Organization, User
from posthog.redis import get_client

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.replay_vision.backend import quota
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.capacity import InFlight, in_flight_headroom
from products.replay_vision.backend.core.constants import (
    MAX_IN_FLIGHT_APPLIES_PER_SCANNER,
    MAX_IN_FLIGHT_APPLIES_PER_TEAM,
    ON_DEMAND_RESERVED_SCANNER_SLOTS,
    ON_DEMAND_RESERVED_TEAM_SLOTS,
)
from products.replay_vision.backend.enqueue_claims import _scanner_key, _team_key, try_claim_enqueue_slot
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage
from products.replay_vision.backend.models.replay_scanner import (
    SETTLE_INTERVAL,
    ReplayScanner,
    ScannerDisabledReason,
    ScannerModel,
    ScannerType,
    SweepPauseReason,
)
from products.replay_vision.backend.models.replay_scanner_backfill import BackfillStatus, ReplayScannerBackfill
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.queries import excluded_sessions
from products.replay_vision.backend.queries.filter_errors import FILTER_ERROR_RECHECK, filter_error_message
from products.replay_vision.backend.queries.scanner_candidate_query import (
    DEFAULT_CANDIDATE_LIMIT,
    SWEEP_EVENTS_LOOKBACK,
    CandidateBatch,
    CandidateSession,
    build_candidate_batch,
)
from products.replay_vision.backend.temporal.activities.advance_scanner_watermark import (
    advance_scanner_watermark_activity,
)
from products.replay_vision.backend.temporal.activities.check_scanner_budget import check_scanner_budget
from products.replay_vision.backend.temporal.activities.count_in_flight_applies import count_in_flight_applies
from products.replay_vision.backend.temporal.activities.find_scanner_candidates import find_scanner_candidates
from products.replay_vision.backend.temporal.activities.sweep_scanner_tick import sweep_scanner_tick_activity
from products.replay_vision.backend.temporal.constants import (
    DEEP_SPEND_WINDOW_DAYS,
    DEEP_SWEEP_INTERVAL,
    DEEP_SWEEP_MAX_WINDOW,
    DEEP_SWEEP_READ_BUDGET_BYTES_PER_DAY,
    PRIMING_LOOKBACK,
    PRIMING_SCAN_SESSIONS,
    SWEEP_READ_BUDGET_BYTES_24H,
)
from products.replay_vision.backend.temporal.snapshots import BackfillScannerSnapshot
from products.replay_vision.backend.temporal.sweep_cadence import (
    SWEEP_PAUSE_RECHECK,
    SWEEP_PAUSE_RECHECK_EXPERIMENT_PAUSED,
)
from products.replay_vision.backend.temporal.sweep_types import (
    AdvanceScannerWatermarkInputs,
    CandidateSessionPayload,
    CheckScannerBudgetInputs,
    FindScannerCandidatesInputs,
    FindScannerCandidatesOutput,
    SweepScannerInputs,
    SweepScannerTickOutput,
    watermark_advance,
)
from products.replay_vision.backend.temporal.sweep_workflow import SweepScannerWorkflow
from products.replay_vision.backend.tests.helpers import (
    create_experiment,
    make_scanner,
    seed_scanner_spend,
    snapshot_for,
    unsynced_allowance,
    update_experiment,
)
from products.replay_vision.backend.variant_analysis import VARIANT_ANALYSIS_TAG
from products.session_replay.backend.facade.api import bump_stuck_counter
from products.session_replay.backend.facade.contracts import BumpStuckCounterInput

# Every scanner built below runs on this model, so its price sets what one observation draws.
_OBSERVATION_CREDITS = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH)


_ACTIVITY = "products.replay_vision.backend.temporal.activities.find_scanner_candidates"
_TICK = "products.replay_vision.backend.temporal.activities.sweep_scanner_tick"


def _wire_batch(mock_query: MagicMock) -> None:
    """Let tests keep expressing the fetched batch as `run.return_value`.

    The activity asks for a `CandidateBatch` now; building it from the same list keeps the old
    meaning (keyset at the last fetched row, saturated when the batch filled).
    """

    def run_batch(dispatch_limit: int, **_: object) -> CandidateBatch:
        fetched = mock_query.return_value.run() or []
        return build_candidate_batch(fetched, fetched, dispatch_limit, dispatch_limit)

    mock_query.return_value.run_batch.side_effect = run_batch


@contextmanager
def _patched_queries() -> Iterator[tuple[MagicMock, MagicMock]]:
    """Patch both candidate queries at the activity's import site, with an empty fast batch by default."""
    with (
        patch(f"{_ACTIVITY}.ScannerCandidateQuery") as MockQuery,
        patch(f"{_ACTIVITY}.WindowedCandidateQuery") as MockDeep,
    ):
        MockQuery.return_value.run.return_value = []
        MockQuery.return_value.matches_on_events.return_value = True
        MockDeep.return_value.run.return_value = []
        _wire_batch(MockQuery)
        yield MockQuery, MockDeep


_PAST_DEEP_INTERVAL = DEEP_SWEEP_INTERVAL + dt.timedelta(hours=1)
_WITHIN_DEEP_INTERVAL = DEEP_SWEEP_INTERVAL - dt.timedelta(hours=1)


def _make_scanner(**overrides) -> ReplayScanner:
    # Primed by default so only the priming-specific tests exercise the one-off pass.
    return make_scanner(**{"name": "sweep-scanner", "primed_at": timezone.now(), **overrides})


def _settle_edit_clock(scanner: ReplayScanner) -> None:
    """Make the scanner read as unedited since its last deep pass.

    Records an attempt one interval ago and backdates `updated_at` behind it, because the edit check
    compares those two. Queryset update, since `auto_now` would stamp `updated_at` back to now.
    """
    if scanner.sweep_state.deep_swept_through is None:
        return
    # The last pass ran when it last made progress, so a scanner far behind is still due at any factor.
    attempted = scanner.sweep_state.deep_swept_through
    ReplayScanner.objects.filter(pk=scanner.pk).update(updated_at=attempted - dt.timedelta(minutes=1))
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(deep_attempted_at=attempted)
    scanner.refresh_from_db()


def _seed_in_flight_observations(scanner: ReplayScanner, *, count: int) -> None:
    # Pending rows reserve credits live from their snapshot model. They settle no receipt until success.
    snapshot = snapshot_for(scanner)
    ReplayObservation.objects.bulk_create(
        ReplayObservation(
            scanner=scanner,
            team=scanner.team,
            session_id=f"in-flight-{i}",
            status=ObservationStatus.PENDING,
            scanner_snapshot=snapshot,
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        for i in range(count)
    )


# find_scanner_candidates


@pytest.mark.django_db(transaction=True)
class TestFindScannerCandidatesActivity:
    def test_returns_empty_when_scanner_missing(self) -> None:
        result = find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=uuid.uuid4(), team_id=999))
        assert result == FindScannerCandidatesOutput(candidates=[], saturated=False)

    def test_an_experiment_scanner_without_a_creator_skips_before_any_read(self) -> None:
        # Every exposure read and every scan's variant lookup refuse a userless principal, so a tick
        # that queried or dispatched anyway could only produce refusals.
        scanner = _make_scanner(scanner_type=ScannerType.EXPERIMENT, created_by=None)
        experiment = create_experiment(scanner.team, "orphan-flag", launched=True, variants=["control", "test"])
        scanner.scanner_config = {"prompt": "p", "experiment_id": experiment.id}
        scanner.save()

        with _patched_queries() as (fast_query, deep_query):
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result.candidates == [] and result.swept_through is None
        assert not fast_query.called and not deep_query.called

    @parameterized.expand([("paused",), ("ended",), ("archived",), ("deleted",)])
    def test_an_experiment_that_is_not_running_stops_the_sweep(self, state: str) -> None:
        # Paused, ended, and archived experiments come back (resume, or reset and relaunch), and a
        # disabled scanner has no schedule to notice that, so those skip the tick and stay enabled.
        # Their watermarks move to now, or a comeback would bill the whole gap. Only a deleted
        # experiment disables.
        scanner = _make_scanner(scanner_type=ScannerType.EXPERIMENT)
        experiment = create_experiment(scanner.team, "over-flag", launched=True, variants=["control", "test"])
        scanner.scanner_config = {"prompt": "p", "experiment_id": experiment.id}
        scanner.save()
        if state == "paused":
            flag = FeatureFlag.objects.get(id=experiment.feature_flag_id)
            flag.active = False
            flag.save()
        elif state == "ended":
            # Ended before the scanner's watermark, so the run is already swept to its end.
            update_experiment(experiment, end_date=timezone.now() - dt.timedelta(days=1))
        elif state == "archived":
            # No end date: no known end to sweep up to, so it stops like a pause.
            update_experiment(experiment, archived=True)
        else:
            update_experiment(experiment, deleted=True)

        with (
            _patched_queries() as (fast_query, deep_query),
            patch(f"{_ACTIVITY}.pause_scanner_scouts") as pause_scouts,
        ):
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result.candidates == []
        assert not fast_query.called and not deep_query.called
        # Once the data stops changing, the variant analysis scout would only re-read it on the
        # customer's bill. A pause resumes, so its scout sits the pause out. Only a deleted experiment
        # turns the scanner off, so only then do its other scouts stop too.
        assert pause_scouts.called is (state != "paused")
        if pause_scouts.called:
            assert pause_scouts.call_args.kwargs["tag"] == (None if state == "deleted" else VARIANT_ANALYSIS_TAG)
        scanner.refresh_from_db()
        assert scanner.enabled is (state != "deleted")
        if state != "deleted":
            settled_now = timezone.now() - SETTLE_INTERVAL
            assert result.swept_through is not None and result.deep_swept_through is not None
            assert abs(result.swept_through - settled_now) < dt.timedelta(minutes=1)
            assert result.deep_swept_through == result.swept_through
            recheck = SWEEP_PAUSE_RECHECK_EXPERIMENT_PAUSED if state == "paused" else SWEEP_PAUSE_RECHECK
            assert scanner.sweep_state.sweep_pause_reason == SweepPauseReason.EXPERIMENT_NOT_RUNNING
            assert scanner.sweep_state.sweep_paused_until is not None
            assert abs(scanner.sweep_state.sweep_paused_until - (timezone.now() + recheck)) < dt.timedelta(minutes=1)

    @parameterized.expand([("deleted_experiment",), ("no_ai_consent",)])
    def test_an_experiment_scanner_stays_on_until_its_scout_is_paused(self, cause: str) -> None:
        # A disabled scanner has no schedule left to retry the pause, and the scout would keep
        # running on the customer's bill. So the scanner stays on until a later tick pauses it.
        scanner = _make_scanner(scanner_type=ScannerType.EXPERIMENT)
        experiment = create_experiment(scanner.team, "deleted-flag", launched=True, variants=["control", "test"])
        scanner.scanner_config = {"prompt": "p", "experiment_id": experiment.id}
        scanner.save()
        if cause == "deleted_experiment":
            update_experiment(experiment, deleted=True)
        else:
            Organization.objects.filter(pk=scanner.team.organization_id).update(is_ai_data_processing_approved=False)
        inputs = FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)

        with (
            _patched_queries() as (fast_query, deep_query),
            patch(f"{_ACTIVITY}.pause_scanner_scouts", side_effect=RuntimeError("signals down")),
        ):
            result = find_scanner_candidates(inputs)

        assert result.candidates == []
        assert not fast_query.called and not deep_query.called
        scanner.refresh_from_db()
        assert scanner.enabled is True

        with _patched_queries(), patch(f"{_ACTIVITY}.pause_scanner_scouts") as pause_scouts:
            find_scanner_candidates(inputs)

        assert pause_scouts.called
        scanner.refresh_from_db()
        expected_reason = (
            ScannerDisabledReason.EXPERIMENT_DELETED
            if cause == "deleted_experiment"
            else ScannerDisabledReason.NO_AI_CONSENT
        )
        assert (scanner.enabled, scanner.disabled_reason) == (False, expected_reason)

    @parameterized.expand([("fast_walk_behind_the_end", False), ("only_the_deep_pass_behind", True)])
    def test_an_ended_experiment_is_swept_up_to_its_end_before_it_stops(self, _name: str, fast_at_end: bool) -> None:
        # Jumping to now on the first tick after the end would drop the run's last sessions and the
        # late arrivals the deep pass catches, which skews the per-variant readout.
        end = timezone.now() - dt.timedelta(hours=1)
        scanner = _make_scanner(
            scanner_type=ScannerType.EXPERIMENT,
            last_swept_at=end if fast_at_end else end - dt.timedelta(hours=2),
            deep_swept_through=end - dt.timedelta(hours=2),
        )
        scanner.created_by = User.objects.create_and_join(scanner.team.organization, "sweeper@example.com", None)
        experiment = create_experiment(scanner.team, "ended-flag", launched=True, variants=["control", "test"])
        update_experiment(experiment, end_date=end)
        scanner.scanner_config = {"prompt": "p", "experiment_id": experiment.id}
        scanner.save()

        with _patched_queries() as (fast_query, _deep_query):
            fast_query.return_value.settle_cutoff = end
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert fast_query.call_args.kwargs["until"] == end
        assert fast_query.return_value.run_batch.called is not fast_at_end
        # Held at the end rather than moved to now, so the deep pass can still finish behind it.
        assert result.swept_through == end

    def test_a_legacy_column_targeted_scanner_is_never_disabled(self) -> None:
        # Scanners that target an experiment through the column predate the lifecycle gate;
        # flipping them off on deploy would change scanners that exist today.
        scanner = _make_scanner(experiment_targeting=None)
        experiment = create_experiment(scanner.team, "legacy-flag", launched=True, variants=["control", "test"])
        update_experiment(experiment, end_date=timezone.now())
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            experiment_targeting={"experiment_id": experiment.id, "variant": None, "variants": None}
        )

        with _patched_queries():
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        scanner.refresh_from_db()
        assert scanner.enabled is True

    def test_returns_empty_when_scanner_belongs_to_other_team(self) -> None:
        scanner = _make_scanner()
        result = find_scanner_candidates(
            FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id + 1)
        )
        assert result == FindScannerCandidatesOutput(candidates=[], saturated=False)

    def test_returns_empty_when_scanner_is_disabled(self) -> None:
        scanner = _make_scanner(enabled=False)
        result = find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        assert result == FindScannerCandidatesOutput(candidates=[], saturated=False)

    @parameterized.expand([("creator_left_org",), ("creator_deactivated",), ("no_ai_consent",)])
    def test_a_scanner_that_cannot_spend_is_turned_off_before_any_read(self, case: str) -> None:
        scanner = _make_scanner()
        if case != "no_ai_consent":
            creator = User.objects.create_user(email="creator@example.com", password="x", first_name="c")
            if case == "creator_deactivated":
                scanner.team.organization.members.add(creator)
                User.objects.filter(pk=creator.pk).update(is_active=False)
            scanner.created_by = creator
            scanner.save(update_fields=["created_by"])
        else:
            Organization.objects.filter(pk=scanner.team.organization_id).update(is_ai_data_processing_approved=False)

        with _patched_queries() as (fast_query, deep_query):
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result == FindScannerCandidatesOutput(candidates=[], saturated=False)
        assert not fast_query.called and not deep_query.called
        scanner.refresh_from_db()
        assert not scanner.enabled
        assert scanner.disabled_reason == (
            ScannerDisabledReason.NO_AI_CONSENT
            if case == "no_ai_consent"
            else ScannerDisabledReason.CREATOR_LOST_ACCESS
        )

    def test_targeted_scanner_with_no_creator_skips_instead_of_failing(self) -> None:
        # The exposure filter refuses userless principals, so a deleted creator would otherwise
        # raise out of the activity and fail every scheduled tick forever. The skip also keeps the
        # watermark still, so access restored later resumes from where scanning stopped.
        scanner = _make_scanner(created_by=None, experiment_targeting={"experiment_id": 12345})
        result = find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        assert result == FindScannerCandidatesOutput(candidates=[], saturated=False)

    def test_proceeds_when_created_by_is_null(self) -> None:
        scanner = _make_scanner(created_by=None)
        with patch(
            "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
        ) as MockQuery:
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = []
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )
        assert result.saturated is False
        MockQuery.return_value.run.assert_called_once()

    def test_runs_candidate_query_and_returns_results(self) -> None:
        scanner = _make_scanner()
        watermark_arg = scanner.sweep_state.last_swept_at
        candidate_a = CandidateSession(
            session_id="sess-a", session_end=dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC)
        )
        candidate_b = CandidateSession(
            session_id="sess-b", session_end=dt.datetime(2026, 5, 1, 10, 5, 0, tzinfo=dt.UTC)
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
        ) as MockQuery:
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = [candidate_a, candidate_b]
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result.saturated is False
        assert [(c.session_id, c.session_end) for c in result.candidates] == [
            ("sess-a", candidate_a.session_end),
            ("sess-b", candidate_b.session_end),
        ]
        _, query_kwargs = MockQuery.call_args
        assert query_kwargs["last_swept_at"] == watermark_arg
        assert query_kwargs["last_seen_session_id"] is None
        assert query_kwargs["sampling_rate"] == scanner.sampling_rate
        assert query_kwargs["events_lookback"] == SWEEP_EVENTS_LOOKBACK

    def test_skips_sessions_quarantined_by_the_stuck_counter(self) -> None:
        # A session past the stuck threshold has burned two whole rasterizer retry envelopes;
        # dispatching it again wastes up to an hour of shared render capacity per sweep tick.
        scanner = _make_scanner()
        candidate_ok = CandidateSession(
            session_id="sess-ok", session_end=dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC)
        )
        candidate_stuck = CandidateSession(
            session_id="sess-stuck", session_end=dt.datetime(2026, 5, 1, 10, 5, 0, tzinfo=dt.UTC)
        )

        async_to_sync(bump_stuck_counter)(
            BumpStuckCounterInput(team_id=scanner.team_id, session_id="sess-stuck", killed_worker=True)
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
        ) as MockQuery:
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = [candidate_ok, candidate_stuck]
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert [c.session_id for c in result.candidates] == ["sess-ok"]

    def test_threads_last_seen_session_id_when_set(self) -> None:
        scanner = _make_scanner(last_seen_session_id="prev-id")

        with patch(
            "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
        ) as MockQuery:
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = []
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        _, query_kwargs = MockQuery.call_args
        assert query_kwargs["last_seen_session_id"] == "prev-id"

    def test_marks_saturated_when_at_candidate_limit(self) -> None:
        scanner = _make_scanner()
        candidates = [
            CandidateSession(
                session_id=f"sess-{i:04d}",
                session_end=dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC) + dt.timedelta(seconds=i),
            )
            for i in range(DEFAULT_CANDIDATE_LIMIT)
        ]

        with patch(
            "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
        ) as MockQuery:
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = candidates
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result.saturated is True
        assert len(result.candidates) == DEFAULT_CANDIDATE_LIMIT

    @parameterized.expand(
        [
            # Nothing swept yet, so there is no range behind the watermark to catch up on.
            ("first_sweep", None, True),
            # Nothing the narrow events window could have cost this scanner, so nothing to catch up on.
            ("no_events_filters", _PAST_DEEP_INTERVAL, False),
        ]
    )
    def test_deep_pass_skipped_but_watermark_still_advances(
        self, _name: str, deep_watermark_age: dt.timedelta | None, matches_on_events: bool
    ) -> None:
        scanner = _make_scanner(
            deep_swept_through=None if deep_watermark_age is None else dt.datetime.now(dt.UTC) - deep_watermark_age
        )
        _settle_edit_clock(scanner)

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.matches_on_events.return_value = matches_on_events
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        MockDeep.assert_not_called()
        assert result.deep_candidates == []
        # Parking the watermark instead would hand a later tick an arbitrarily wide catch-up window.
        assert result.deep_swept_through == scanner.sweep_state.last_swept_at

    @parameterized.expand(
        [
            # Spend on the deep pass stretches its interval, so 7h since the last pass is not yet due.
            ("deep_spend_stretches_interval", True, False),
            # The same spend attributed to the frequent sweep must not: reading the wrong bucket here
            # would throttle the deep pass on the fast pass's bill, and vice versa.
            ("fast_spend_does_not", False, True),
        ]
    )
    def test_deep_interval_stretches_on_deep_spend_only(
        self, _name: str, spend_is_deep: bool, expect_run: bool
    ) -> None:
        # Deep spend is priced as a daily rate over DEEP_SPEND_WINDOW_DAYS, so one bucket carries the
        # whole window: 32 budgets here is 4 budgets a day, capped to DEEP_SWEEP_MAX_FACTOR.
        hour = dt.datetime.now(dt.UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        spend = {hour: DEEP_SWEEP_READ_BUDGET_BYTES_PER_DAY * 4 * DEEP_SPEND_WINDOW_DAYS}
        scanner = _make_scanner(
            deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL,
            deep_read_bytes_by_hour=spend if spend_is_deep else None,
            fast_read_bytes_by_hour=None if spend_is_deep else spend,
        )
        _settle_edit_clock(scanner)

        with _patched_queries() as (MockQuery, MockDeep):
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        assert MockDeep.called is expect_run

    @parameterized.expand(
        [
            # Neither path finishes its window. Cadence used to be measured from the progress
            # watermark, so a pass that ended early cleared the gate again on the next tick with
            # headroom and skipped the stretch entirely, for exactly the scanners it exists to slow.
            ("saturated_batch", "saturate"),
            ("failed_query", "raise"),
        ]
    )
    def test_a_cut_short_pass_still_waits_out_the_interval(self, _name: str, mode: str) -> None:
        hour = dt.datetime.now(dt.UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        # Spend stretches the interval to its cap, and the watermark starts further back than that so the
        # first tick is genuinely due.
        scanner = _make_scanner(
            deep_swept_through=dt.datetime.now(dt.UTC) - dt.timedelta(hours=72),
            deep_read_bytes_by_hour={hour: DEEP_SWEEP_READ_BUDGET_BYTES_PER_DAY * 4 * DEEP_SPEND_WINDOW_DAYS},
        )
        _settle_edit_clock(scanner)

        def run_tick() -> bool:
            with _patched_queries() as (MockQuery, MockDeep):
                if mode == "raise":
                    MockDeep.return_value.run.side_effect = Exception("clickhouse timeout")
                else:
                    MockDeep.return_value.run.return_value = [
                        CandidateSession(session_id=f"deep-{i}", session_end=dt.datetime(2026, 5, 1, tzinfo=dt.UTC))
                        for i in range(DEFAULT_CANDIDATE_LIMIT)
                    ]
                find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
                return bool(MockDeep.called)

        assert run_tick() is True
        scanner.refresh_from_db()
        # Stamped even when the query never returned, or a failing pass would retry every tick.
        assert scanner.sweep_state.deep_attempted_at is not None
        assert run_tick() is False

    def test_a_full_batch_resumes_instead_of_rewalking(self) -> None:
        # The walk is oldest-first, so everything below the last row is covered and the watermark can
        # move there. Re-walking from the window start instead would spend the whole next pass
        # re-finding rows it already dispatched, and a scanner that always fills up would never finish.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        _settle_edit_clock(scanner)
        stopped_at = dt.datetime(2026, 5, 1, 6, 0, tzinfo=dt.UTC)
        batch = [
            CandidateSession(session_id=f"deep-{i}", session_end=stopped_at) for i in range(DEFAULT_CANDIDATE_LIMIT)
        ]

        with _patched_queries() as (MockQuery, MockDeep):
            MockDeep.return_value.run.return_value = batch
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert result.deep_swept_through == stopped_at
        assert result.deep_keyset_session_id == batch[-1].session_id

    def test_one_pass_covers_at_most_the_window_cap(self) -> None:
        # A scanner far behind would otherwise open a window as wide as its backlog, which is both
        # slow and unbounded in cost, and a pass that cannot finish advances nothing at all.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - dt.timedelta(days=30))
        _settle_edit_clock(scanner)

        with _patched_queries() as (MockQuery, MockDeep):
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        kwargs = MockDeep.call_args.kwargs
        assert kwargs["window_end"] == kwargs["window_start"] + DEEP_SWEEP_MAX_WINDOW
        assert kwargs["window_end"] < scanner.sweep_state.last_swept_at
        # Advanced by one cap, so the backlog drains over successive passes rather than in one query.
        assert result.deep_swept_through == kwargs["window_end"]

    def test_editing_the_scanner_drops_the_deep_cursor(self) -> None:
        # A cursor points partway into a window walked under the old filters. Reusing it after an edit
        # leaves everything below it in that window unvisited by the new ones.
        scanner = _make_scanner(
            deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL,
            deep_seen_session_id="stopped-here",
            deep_attempted_at=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL,
        )
        assert (
            scanner.sweep_state.deep_attempted_at is not None
            and scanner.updated_at > scanner.sweep_state.deep_attempted_at
        )

        with _patched_queries() as (MockQuery, MockDeep):
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        assert MockDeep.call_args.kwargs["cursor_session_id"] is None
        assert MockDeep.call_args.kwargs["cursor_end_time"] is None

    def test_no_deep_query_when_the_activity_has_no_time_left(self) -> None:
        # A sliver of budget buys a query certain to time out, and the cadence stamp goes with it,
        # which at a stretched factor costs a week of catch-up for nothing.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        _settle_edit_clock(scanner)
        before = scanner.sweep_state.deep_attempted_at

        with (
            _patched_queries() as (MockQuery, MockDeep),
            patch(f"{_ACTIVITY}._seconds_left", return_value=60.0),
        ):
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        MockDeep.assert_not_called()
        scanner.refresh_from_db()
        # Unmoved: a skipped pass must not spend the cadence, which at a stretched factor is a week.
        assert scanner.sweep_state.deep_attempted_at == before

    def test_an_unedited_scanner_keeps_its_cursor(self) -> None:
        # The mirror of dropping it. Comparing the edit time against the swept position instead of the
        # attempt time drops the cursor on every scanner whose watermark lags, which is all of them.
        # Past the interval, so the pass is actually due, with the edit older still.
        attempted = dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL
        scanner = _make_scanner(
            deep_swept_through=dt.datetime.now(dt.UTC) - dt.timedelta(days=20),
            deep_seen_session_id="stopped-here",
            deep_attempted_at=attempted,
        )
        ReplayScanner.objects.filter(pk=scanner.pk).update(updated_at=attempted - dt.timedelta(hours=1))

        with _patched_queries() as (MockQuery, MockDeep):
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        assert MockDeep.call_args.kwargs["cursor_session_id"] == "stopped-here"

    def test_deep_pass_failure_does_not_discard_the_fast_batch(self) -> None:
        # The fast pass has already paid for its reads by this point. Letting a catch-up failure fail
        # the activity throws those candidates away and Temporal re-runs the whole tick, reads included.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        _settle_edit_clock(scanner)
        fast = [CandidateSession(session_id="fast-1", session_end=dt.datetime(2026, 5, 1, 6, 0, tzinfo=dt.UTC))]

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.run.return_value = fast
            MockDeep.return_value.run.side_effect = Exception("clickhouse timeout")
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert [c.session_id for c in result.candidates] == ["fast-1"]
        assert result.deep_candidates == []
        # Not advanced: the range behind the watermark still has not been walked.
        assert result.deep_swept_through is None

    def test_deep_pass_runs_once_more_after_the_query_loses_its_event_filters(self) -> None:
        # The range behind the watermark was swept under the old filters, with the fast pass's narrow
        # events window costing it candidates. Skipping on the new filters would strand them there:
        # the fast pass never looks back, so this is the only pass that revisits that range.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        assert scanner.sweep_state.deep_swept_through is not None

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.matches_on_events.return_value = False
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        MockDeep.assert_called_once()

    def test_stale_deep_watermark_runs_full_width_catchup(self) -> None:
        deep_watermark = dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL
        scanner = _make_scanner(deep_swept_through=deep_watermark)
        straggler = CandidateSession(
            session_id="deep-sess", session_end=dt.datetime(2026, 5, 1, 6, 0, 0, tzinfo=dt.UTC)
        )

        with _patched_queries() as (MockQuery, MockDeep):
            MockDeep.return_value.run.return_value = [straggler]
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        _, deep_kwargs = MockDeep.call_args
        assert deep_kwargs["window_start"] == deep_watermark
        assert deep_kwargs["window_end"] == scanner.sweep_state.last_swept_at
        assert deep_kwargs["exclude_session_ids"] == []
        assert [c.session_id for c in result.deep_candidates] == ["deep-sess"]
        assert result.deep_swept_through == scanner.sweep_state.last_swept_at

    @parameterized.expand(
        [
            ("fresh_watermark_skips", _WITHIN_DEEP_INTERVAL, False),
            ("stale_watermark_runs", _PAST_DEEP_INTERVAL, True),
        ]
    )
    def test_deep_pass_gated_on_watermark_age(self, _name: str, watermark_age: dt.timedelta, expect_run: bool) -> None:
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - watermark_age)
        straggler = CandidateSession(session_id="deep-a", session_end=dt.datetime(2026, 5, 1, 6, 0, tzinfo=dt.UTC))

        with _patched_queries() as (MockQuery, MockDeep):
            MockDeep.return_value.run.return_value = [straggler]
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id, candidate_limit=5)
            )

        assert MockDeep.called is expect_run
        if not expect_run:
            assert result.deep_candidates == []
            assert result.deep_swept_through is None
            return
        assert [c.session_id for c in result.deep_candidates] == ["deep-a"]
        assert result.deep_swept_through == scanner.sweep_state.last_swept_at

    def test_deep_watermark_seeds_even_when_fast_batch_takes_all_headroom(self) -> None:
        scanner = _make_scanner()
        assert scanner.sweep_state.deep_swept_through is None
        fast = [
            CandidateSession(session_id=f"sess-{i}", session_end=dt.datetime(2026, 5, 1, 10, 0, i, tzinfo=dt.UTC))
            for i in range(2)
        ]

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.run.return_value = fast
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id, candidate_limit=2)
            )

        MockDeep.assert_not_called()
        # Without this the fast watermark keeps advancing while the deep clock stays unset, and the
        # range in between never gets a full-width pass.
        assert result.deep_swept_through == scanner.sweep_state.last_swept_at

    @parameterized.expand(
        [
            ("headroom_left_over", 3, 5, 2),
            ("fast_batch_took_it_all", 5, 5, None),
        ]
    )
    def test_deep_pass_limited_to_headroom_left_by_fast_pass(
        self, _name: str, fast_count: int, limit: int, expected_deep_limit: int | None
    ) -> None:
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        fast = [
            CandidateSession(session_id=f"sess-{i}", session_end=dt.datetime(2026, 5, 1, 10, 0, i, tzinfo=dt.UTC))
            for i in range(fast_count)
        ]

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.run.return_value = fast
            find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id, candidate_limit=limit)
            )

        if expected_deep_limit is None:
            MockDeep.assert_not_called()
            return
        # Both lists dispatch together, so exceeding this would put the tick over the in-flight caps.
        assert MockDeep.call_args.kwargs["candidate_limit"] == expected_deep_limit

    def test_deep_pass_excludes_sessions_with_terminal_observations(self) -> None:
        # The $recording_observed event only lands on success, so excluding on it would hand these
        # sessions back on every tick and the walk would never move past them.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        for session_id, status in (("failed-sess", ObservationStatus.FAILED), ("ok-sess", ObservationStatus.SUCCEEDED)):
            ReplayObservation.objects.create(
                scanner=scanner,
                team=scanner.team,
                session_id=session_id,
                status=status,
                scanner_snapshot={"model": scanner.model},
                triggered_by=ObservationTrigger.SCHEDULE,
                completed_at=dt.datetime.now(dt.UTC),
            )

        with _patched_queries() as (MockQuery, MockDeep):
            find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id, candidate_limit=5)
            )

        excluded = MockDeep.call_args.kwargs["exclude_session_ids"]
        assert sorted(excluded) == ["failed-sess", "ok-sess"]
        # The ingested event is no longer consulted, so it cannot suppress a candidate either.
        assert "exclude_observed_by_scanner" not in MockDeep.call_args.kwargs

    def test_observed_sessions_are_not_redispatched(self) -> None:
        # A growing recording matches the fast walk again after it was observed, and past the exclusion
        # cap the deep walk returns observed sessions too. Dispatching them would start apply workflows
        # that the unique constraint then refuses.
        scanner = _make_scanner(deep_swept_through=dt.datetime.now(dt.UTC) - _PAST_DEEP_INTERVAL)
        _settle_edit_clock(scanner)
        for session_id in ("seen-1", "seen-2"):
            ReplayObservation.objects.create(
                scanner=scanner,
                team=scanner.team,
                session_id=session_id,
                status=ObservationStatus.SUCCEEDED,
                scanner_snapshot={"model": scanner.model},
                triggered_by=ObservationTrigger.SCHEDULE,
                completed_at=dt.datetime.now(dt.UTC),
            )
        batch = [
            CandidateSession(session_id="seen-2", session_end=dt.datetime(2026, 5, 1, 6, 0, tzinfo=dt.UTC)),
            CandidateSession(session_id="fresh", session_end=dt.datetime(2026, 5, 1, 7, 0, tzinfo=dt.UTC)),
        ]
        fast_end = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        fast_batch = [
            CandidateSession(session_id="fresh-fast", session_end=fast_end - dt.timedelta(minutes=1)),
            CandidateSession(session_id="seen-1", session_end=fast_end),
        ]

        with _patched_queries() as (MockQuery, MockDeep):
            MockQuery.return_value.run.return_value = fast_batch
            MockDeep.return_value.run.return_value = batch
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert [c.session_id for c in result.candidates] == ["fresh-fast"]
        assert result.keyset_session_id == "seen-1"
        assert [c.session_id for c in result.deep_candidates] == ["fresh"]
        # The filtered rows still count as covered ground, so the walk moves past them.
        assert result.deep_swept_through is not None

    _NEGATIVE_QUERY = {
        "kind": "RecordingsQuery",
        "properties": [{"key": "$host", "value": ["internal.example.com"], "operator": "is_not", "type": "event"}],
    }

    def test_fully_excluded_batch_still_advances_the_keyset(self) -> None:
        # Falling back to the last surviving candidate would leave the keyset where it was and refetch
        # the same excluded rows forever.
        scanner = _make_scanner(query=self._NEGATIVE_QUERY)
        fetched = [CandidateSession(session_id="blocked", session_end=dt.datetime(2026, 5, 1, 10, 0, tzinfo=dt.UTC))]

        with (
            patch(f"{_ACTIVITY}.ScannerCandidateQuery") as MockQuery,
            patch.object(excluded_sessions, "excluded_session_ids", return_value={"blocked"}),
        ):
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = fetched
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert MockQuery.call_args.kwargs["skip_negative_blocklists"] is True
        assert result.candidates == []
        assert result.keyset_session_id == "blocked"
        assert result.keyset_end == fetched[0].session_end

    @parameterized.expand(
        [
            ("transient", RuntimeError("clickhouse down"), RuntimeError),
            ("broken_negative_filter", QueryError("Unable to resolve field: event"), ApplicationError),
        ]
    )
    def test_exclusion_failure_fails_the_tick_rather_than_dispatching(
        self, _name: str, error: Exception, raised: type[Exception]
    ) -> None:
        # The in-query blocklists are off by this point, so swallowing this would dispatch unfiltered.
        scanner = _make_scanner(query=self._NEGATIVE_QUERY)

        with (
            patch(f"{_ACTIVITY}.ScannerCandidateQuery") as MockQuery,
            patch.object(excluded_sessions, "excluded_session_ids", side_effect=error),
        ):
            _wire_batch(MockQuery)
            MockQuery.return_value.run.return_value = [
                CandidateSession(session_id="sess-a", session_end=dt.datetime(2026, 5, 1, 10, 0, tzinfo=dt.UTC))
            ]
            with pytest.raises(raised):
                find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        scanner.refresh_from_db()
        assert (scanner.sweep_state.filter_error is not None) is (raised is ApplicationError)

    def test_raises_non_retryable_on_malformed_query(self) -> None:
        scanner = _make_scanner()
        # A payload RecordingsQuery validation rejects; a real (non-recordings) query kind would
        # read as this test driving that product's query runner.
        scanner.query = {"kind": "RecordingsQuery", "date_from": 123}
        scanner.save(update_fields=["query"])

        with pytest.raises(ApplicationError) as exc_info:
            find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        assert exc_info.value.non_retryable is True

    @parameterized.expand(
        [
            ("hogql", QueryError("Unable to resolve field: event"), True),
            ("table_access_denied", TableAccessDeniedError("warehouse_sessions"), True),
            ("regex", wrap_clickhouse_query_error(ServerException("bad regexp", code=427)), True),
            ("too_many_queries", wrap_clickhouse_query_error(ServerException("busy", code=202)), False),
            ("timeout", wrap_clickhouse_query_error(ServerException("slow", code=159)), False),
            ("unknown_identifier", wrap_clickhouse_query_error(ServerException("missing", code=47)), False),
        ]
    )
    def test_a_filter_that_cannot_run_is_recorded_and_skipped_until_the_recheck(
        self, _name: str, error: Exception, is_filter_error: bool
    ) -> None:
        scanner = _make_scanner()
        inputs = FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
        with _patched_queries() as (fast_query, _):
            fast_query.return_value.run_batch.side_effect = error
            with pytest.raises(ApplicationError if is_filter_error else type(error)) as exc_info:
                find_scanner_candidates(inputs)
            scanner.refresh_from_db()
            if not is_filter_error:
                assert scanner.sweep_state.filter_error is None
                return
            assert isinstance(exc_info.value, ApplicationError) and exc_info.value.non_retryable is True
            assert scanner.sweep_state.filter_error == filter_error_message(error)

            fast_query.reset_mock()
            find_scanner_candidates(inputs)
            assert not fast_query.return_value.run_batch.called
            scanner.refresh_from_db()
            assert scanner.sweep_state.sweep_pause_reason == SweepPauseReason.FILTER_ERROR
            assert scanner.sweep_state.filter_error_at is not None
            assert scanner.sweep_state.sweep_paused_until == scanner.sweep_state.filter_error_at + FILTER_ERROR_RECHECK

            ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
                filter_error_at=timezone.now() - FILTER_ERROR_RECHECK - dt.timedelta(minutes=1)
            )
            _wire_batch(fast_query)
            find_scanner_candidates(inputs)
            assert fast_query.return_value.run_batch.called
        scanner.refresh_from_db()
        assert scanner.sweep_state.filter_error is None

    def test_editing_the_filter_clears_its_error(self) -> None:
        scanner = _make_scanner()
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            filter_error="broken", filter_error_at=timezone.now()
        )
        scanner.refresh_from_db()
        scanner.query = {"kind": "RecordingsQuery", "filter_test_accounts": True}
        scanner.save()
        scanner.refresh_from_db()
        assert scanner.sweep_state.filter_error is None and scanner.sweep_state.filter_error_at is None

    def test_priming_pass_runs_once_for_a_never_swept_scanner(self) -> None:
        scanner = _make_scanner(primed_at=None)
        primed = [
            CandidateSession(session_id="prime-a", session_end=dt.datetime(2026, 5, 1, 9, 0, tzinfo=dt.UTC)),
            CandidateSession(session_id="prime-b", session_end=dt.datetime(2026, 5, 1, 8, 0, tzinfo=dt.UTC)),
        ]
        with (
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
            ) as MockFast,
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.WindowedCandidateQuery"
            ) as MockWindowed,
        ):
            _wire_batch(MockFast)
            MockFast.return_value.run.return_value = []
            MockWindowed.return_value.run.return_value = primed
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )

        assert [c.session_id for c in result.priming_candidates] == ["prime-a", "prime-b"]
        windowed_kwargs = MockWindowed.call_args.kwargs
        # Priming ignores the scanner's sampling rate (examples now) and stays behind the fast walk.
        assert windowed_kwargs["sampling_rate"] == 1.0
        assert windowed_kwargs["candidate_limit"] == PRIMING_SCAN_SESSIONS
        assert windowed_kwargs["window_end"] == scanner.sweep_state.last_swept_at
        scanner.refresh_from_db()
        assert scanner.sweep_state.primed_at is not None

        # One-shot: the next tick must not prime again.
        with (
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
            ) as MockFast,
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.WindowedCandidateQuery"
            ) as MockWindowed,
        ):
            _wire_batch(MockFast)
            MockFast.return_value.run.return_value = []
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )
        assert result.priming_candidates == []
        MockWindowed.assert_not_called()

    def test_priming_defers_when_the_fast_batch_spends_the_whole_headroom(self) -> None:
        # Priming shares the tick's in-flight budget; without headroom it must wait for a later tick
        # (and stay armed), never dispatch past the caps.
        scanner = _make_scanner(primed_at=None)
        fast = [
            CandidateSession(session_id=f"sess-{i}", session_end=dt.datetime(2026, 5, 1, 10, i, tzinfo=dt.UTC))
            for i in range(2)
        ]
        with (
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
            ) as MockFast,
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.WindowedCandidateQuery"
            ) as MockWindowed,
        ):
            _wire_batch(MockFast)
            MockFast.return_value.run.return_value = fast
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id, candidate_limit=2)
            )
        assert result.priming_candidates == []
        MockWindowed.assert_not_called()
        scanner.refresh_from_db()
        assert scanner.sweep_state.primed_at is None

    def test_priming_skipped_but_marked_when_watermark_covers_the_window(self) -> None:
        # A scanner that sat unswept for over the priming lookback has nothing behind the fast walk to
        # prime from; the pass must still be marked done so it never re-arms.
        scanner = _make_scanner(primed_at=None, last_swept_at=timezone.now() - PRIMING_LOOKBACK * 2)
        with (
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.ScannerCandidateQuery"
            ) as MockFast,
            patch(
                "products.replay_vision.backend.temporal.activities.find_scanner_candidates.WindowedCandidateQuery"
            ) as MockWindowed,
        ):
            _wire_batch(MockFast)
            MockFast.return_value.run.return_value = []
            result = find_scanner_candidates(
                FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id)
            )
        assert result.priming_candidates == []
        MockWindowed.assert_not_called()
        scanner.refresh_from_db()
        assert scanner.sweep_state.primed_at is not None


# advance_scanner_watermark_activity


@pytest.mark.django_db(transaction=True)
class TestAdvanceScannerWatermarkActivity:
    def test_updates_watermark_and_last_seen(self) -> None:
        scanner = _make_scanner()
        new_watermark = dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC)

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=new_watermark,
                new_last_seen_session_id="last-id",
            )
        )

        scanner.refresh_from_db()
        assert scanner.sweep_state.last_swept_at == new_watermark
        assert scanner.sweep_state.last_seen_session_id == "last-id"

    @parameterized.expand([("re_enabled_mid_tick", True), ("untouched", False)])
    def test_advance_applies_only_from_the_watermark_the_tick_started_at(self, _name: str, re_enabled: bool) -> None:
        scanner = _make_scanner(last_swept_at=timezone.now() - dt.timedelta(hours=6))
        swept_through = scanner.sweep_state.last_swept_at + dt.timedelta(hours=1)
        with _patched_queries() as (MockQuery, _):
            MockQuery.return_value.settle_cutoff = swept_through
            found = find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        if re_enabled:
            scanner.refresh_from_db()
            scanner.enabled = False
            scanner.save()
            scanner.enabled = True
            scanner.save()
        reset_to = ReplayScanner.objects.get(pk=scanner.pk).sweep_state.last_swept_at

        advance = watermark_advance(scanner.id, found)
        assert advance is not None
        advance_scanner_watermark_activity(advance)

        scanner.refresh_from_db()
        assert scanner.sweep_state.last_swept_at == (reset_to if re_enabled else swept_through)

    def test_a_full_save_does_not_clobber_metered_spend(self) -> None:
        # The API saves the whole row on edit. A PATCH landing while the meter writes would restore
        # stale buckets, and the scanner would run its expensive queries at a lower throttle factor.
        hour = dt.datetime.now(dt.UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        scanner = _make_scanner()
        metered = {hour: SWEEP_READ_BUDGET_BYTES_24H * 9}
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            fast_read_bytes_by_hour=metered, deep_read_bytes_by_hour=metered, sweep_read_bytes_by_hour=metered
        )

        stale = ReplayScanner.objects.get(pk=scanner.pk)
        stale.sweep_state.fast_read_bytes_by_hour = None
        stale.sweep_state.deep_read_bytes_by_hour = None
        stale.sweep_state.sweep_read_bytes_by_hour = None
        stale.name = "renamed"
        stale.save()

        reloaded = ReplayScanner.objects.get(pk=scanner.pk)
        assert reloaded.sweep_state.fast_read_bytes_by_hour == metered
        assert reloaded.sweep_state.deep_read_bytes_by_hour == metered
        assert reloaded.sweep_state.sweep_read_bytes_by_hour == metered

    def test_progress_write_keeps_the_attempt_stamp(self) -> None:
        # The stamp and the progress are written at different points in one tick. A whole-object write
        # by the second drops the first, and cadence goes back to being measured from progress.
        now = dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        stamped = now - dt.timedelta(minutes=3)
        scanner = _make_scanner(deep_swept_through=now - dt.timedelta(days=1))
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(deep_attempted_at=stamped)

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=now,
                new_last_seen_session_id="",
                new_last_deep_swept_at=now,
                new_last_deep_seen_session_id="resume-here",
            )
        )

        scanner.refresh_from_db()
        assert scanner.sweep_state.deep_swept_through == now
        assert scanner.sweep_state.deep_seen_session_id == "resume-here"
        assert scanner.sweep_state.deep_attempted_at == stamped

    def test_clears_last_seen_with_empty_string(self) -> None:
        scanner = _make_scanner(last_seen_session_id="stale-id")
        new_watermark = dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC)

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=new_watermark,
                new_last_seen_session_id="",
            )
        )

        scanner.refresh_from_db()
        assert scanner.sweep_state.last_seen_session_id == ""

    def test_advances_deep_watermark_only_when_provided(self) -> None:
        existing_deep = dt.datetime(2026, 5, 1, 6, 0, 0, tzinfo=dt.UTC)
        scanner = _make_scanner(deep_swept_through=existing_deep)
        new_deep = dt.datetime(2026, 5, 1, 11, 0, 0, tzinfo=dt.UTC)

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC),
                new_last_seen_session_id="",
            )
        )
        scanner.refresh_from_db()
        assert scanner.sweep_state.deep_swept_through == existing_deep

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=dt.datetime(2026, 5, 1, 12, 5, 0, tzinfo=dt.UTC),
                new_last_seen_session_id="",
                new_last_deep_swept_at=new_deep,
            )
        )
        scanner.refresh_from_db()
        assert scanner.sweep_state.deep_swept_through == new_deep

    def test_no_op_when_scanner_deleted(self) -> None:
        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=uuid.uuid4(),
                new_last_swept_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
                new_last_seen_session_id="",
            )
        )

    def test_does_not_bump_scanner_version(self) -> None:
        scanner = _make_scanner()
        original_version = scanner.scanner_version

        advance_scanner_watermark_activity(
            AdvanceScannerWatermarkInputs(
                scanner_id=scanner.id,
                new_last_swept_at=dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC),
                new_last_seen_session_id="x",
            )
        )

        scanner.refresh_from_db()
        assert scanner.scanner_version == original_version


# check_scanner_budget


@pytest.mark.parametrize(
    "limit, spent_observations, free_only, expect_capped, org_limit",
    [
        (None, 0, False, False, 1_000_000),
        # No limit set, and heavy spend: never capped, watermark never touched.
        (None, 100, False, False, 1_000_000),
        (20 * _OBSERVATION_CREDITS, 0, False, False, 1_000_000),
        (20 * _OBSERVATION_CREDITS, 10, False, False, 1_000_000),
        # Exactly one observation's worth of room left.
        (20 * _OBSERVATION_CREDITS, 19, False, False, 1_000_000),
        # Credits left, but not enough for one more observation.
        (20 * _OBSERVATION_CREDITS - 1, 19, False, True, 1_000_000),
        (20 * _OBSERVATION_CREDITS, 20, False, True, 1_000_000),
        (None, 100, True, False, 1_000_000),
        # No scanner limit, but the organization's own limit is used up.
        (None, 20, False, True, 20 * _OBSERVATION_CREDITS),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_caps_and_advances_the_watermark(
    limit: int | None, spent_observations: int, free_only: bool, expect_capped: bool, org_limit: int
) -> None:
    scanner = _make_scanner(credit_limit=limit, free_only=free_only)
    stale = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
        last_swept_at=stale, last_seen_session_id="sess-old", deep_swept_through=stale
    )
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=spent_observations)

    with unsynced_allowance(credit_limit=org_limit):
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert output.capped is expect_capped
    assert (scanner.sweep_state.sweep_pause_reason == SweepPauseReason.CREDIT_LIMIT) is expect_capped
    if expect_capped:
        # Skip the capped window rather than backfilling (and billing) it when the limit frees up.
        assert scanner.sweep_state.last_swept_at > stale
        assert scanner.sweep_state.last_seen_session_id == ""
        # The deep pass walks from its own watermark up to the fast one, so a stale value would hand the
        # first uncapped deep sweep exactly the window this reset skips.
        assert scanner.sweep_state.deep_swept_through == scanner.sweep_state.last_swept_at
    else:
        assert scanner.sweep_state.last_swept_at == stale
        assert scanner.sweep_state.last_seen_session_id == "sess-old"
        assert scanner.sweep_state.deep_swept_through == stale


@pytest.mark.django_db(transaction=True)
def test_unsynced_org_skips_the_tick_without_turning_off_or_skipping_sessions() -> None:
    scanner = _make_scanner(free_only=True)
    stale = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
        last_swept_at=stale, deep_swept_through=stale
    )

    with patch.object(quota, "UNSYNCED_ALLOWANCE", None):
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert output.capped is True
    assert scanner.enabled and not scanner.sweep_state.sweep_pause_reason
    assert (scanner.sweep_state.last_swept_at, scanner.sweep_state.deep_swept_through) == (stale, stale)


@pytest.mark.parametrize(
    "credit_limit, spent_observations, expect_turned_off",
    [
        (None, 200, True),
        (100 * _OBSERVATION_CREDITS, 120, False),
        (100 * _OBSERVATION_CREDITS, 200, True),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_free_only_scanner_turns_off_when_the_free_credits_run_out(
    credit_limit: int | None, spent_observations: int, expect_turned_off: bool
) -> None:
    scanner = _make_scanner(credit_limit=credit_limit, free_only=True)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=spent_observations)
    backfills = [
        ReplayScannerBackfill.objects.for_team(scanner.team_id).create(
            scanner=scanner,
            team=scanner.team,
            status=status,
            window_start=dt.datetime(2026, 4, 1 + i, tzinfo=dt.UTC),
            window_end=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            scanner_snapshot=BackfillScannerSnapshot.from_scanner(scanner).model_dump(mode="json"),
            credits_per_observation=_OBSERVATION_CREDITS,
            total_count=10,
        )
        for i, status in enumerate([BackfillStatus.PAUSED_QUOTA, BackfillStatus.COMPLETED])
    ]
    last_edit = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    ReplayScanner.objects.filter(pk=scanner.pk).update(updated_at=last_edit)
    inputs = CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id)

    with (
        unsynced_allowance(credit_limit=1_000_000),
        patch("products.notifications.backend.facade.api.create_notification") as mock_notify,
    ):
        first = check_scanner_budget(inputs)
        second = check_scanner_budget(inputs)

    assert first.capped is True and second.capped is True
    scanner.refresh_from_db()
    assert scanner.enabled is not expect_turned_off
    assert (scanner.updated_at > last_edit) is expect_turned_off
    assert scanner.disabled_reason == (ScannerDisabledReason.FREE_CREDITS_USED if expect_turned_off else None)
    assert [ReplayScannerBackfill.objects.for_team(scanner.team_id).get(pk=b.pk).status for b in backfills] == [
        BackfillStatus.CANCELLED if expect_turned_off else BackfillStatus.PAUSED_QUOTA,
        BackfillStatus.COMPLETED,
    ]
    mock_notify.assert_called_once()
    notification = mock_notify.call_args[0][0]
    assert ("free credits used" in notification.title) is expect_turned_off
    assert ("backfill was canceled" in notification.body) is expect_turned_off


@pytest.mark.django_db(transaction=True)
def test_free_only_scanner_stays_on_until_its_scouts_are_paused() -> None:
    scanner = _make_scanner(free_only=True)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=200)
    inputs = CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id)

    with (
        unsynced_allowance(credit_limit=1_000_000),
        patch("products.notifications.backend.facade.api.create_notification"),
        patch(f"{_ACTIVITY}.pause_scanner_scouts", side_effect=RuntimeError("signals down")),
    ):
        check_scanner_budget(inputs)
    scanner.refresh_from_db()
    assert scanner.enabled is True

    with (
        unsynced_allowance(credit_limit=1_000_000),
        patch("products.notifications.backend.facade.api.create_notification"),
        patch(f"{_ACTIVITY}.pause_scanner_scouts") as pause_scouts,
    ):
        check_scanner_budget(inputs)
    assert pause_scouts.call_args.kwargs["tag"] is None
    scanner.refresh_from_db()
    assert scanner.disabled_reason == ScannerDisabledReason.FREE_CREDITS_USED


@pytest.mark.parametrize("ceiling", ["scanner_limit", "org_limit"])
@pytest.mark.parametrize("case", ["creator_left_org", "no_ai_consent"])
@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_lets_an_unrunnable_scanner_through_to_be_turned_off(case: str, ceiling: str) -> None:
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit if ceiling == "scanner_limit" else None)
    if case == "creator_left_org":
        creator = User.objects.create_user(email="creator@example.com", password="x", first_name="c")
        scanner.created_by = creator
        scanner.save(update_fields=["created_by"])
    else:
        Organization.objects.filter(pk=scanner.team.organization_id).update(is_ai_data_processing_approved=False)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)

    org_limit = 1_000_000 if ceiling == "scanner_limit" else limit
    with unsynced_allowance(credit_limit=org_limit):
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is False


@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_capped_by_in_flight_alone_does_not_advance_the_watermark() -> None:
    # Only adding in-flight reservations pushes this over the limit: a transient spike must skip
    # the tick without burning the permanent watermark advance.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    stale = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
        last_swept_at=stale, last_seen_session_id="sess-old", deep_swept_through=stale
    )
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=10)
    _seed_in_flight_observations(scanner, count=10)

    output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert output.capped is True
    assert scanner.sweep_state.last_swept_at == stale
    assert scanner.sweep_state.last_seen_session_id == "sess-old"
    assert scanner.sweep_state.deep_swept_through == stale


@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_capped_by_in_flight_alone_does_not_notify() -> None:
    # A transient in-flight-only cap may clear itself within minutes as reservations release;
    # notifying there could tell a user their scanner stopped when it's about to resume on its own.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=10)
    _seed_in_flight_observations(scanner, count=10)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is True
    mock_notify.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_notifies_once_per_period_on_settled_exhaustion() -> None:
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        first = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))
        second = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    # The pause is not conditional on the notification: both calls still report capped.
    assert first.capped is True
    assert second.capped is True
    mock_notify.assert_called_once()
    scanner.refresh_from_db()
    assert scanner.sweep_state.limit_notified_period_start is not None


@pytest.mark.parametrize("has_running_backfill", [True, False])
@pytest.mark.django_db(transaction=True)
def test_limit_notification_mentions_a_running_backfill_only_when_there_is_one(has_running_backfill: bool) -> None:
    # The cap holds a running backfill without changing its status, so the notification is the one
    # place that can say why the backfill stalled; scanners without one must not get that line.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    if has_running_backfill:
        ReplayScannerBackfill.objects.for_team(scanner.team_id).create(
            scanner=scanner,
            team=scanner.team,
            window_start=dt.datetime(2026, 4, 1, tzinfo=dt.UTC),
            window_end=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            scanner_snapshot=BackfillScannerSnapshot.from_scanner(scanner).model_dump(mode="json"),
            credits_per_observation=_OBSERVATION_CREDITS,
            total_count=10,
        )

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    mock_notify.assert_called_once()
    body = mock_notify.call_args[0][0].body
    assert ("backfill is on hold" in body) is has_running_backfill


@pytest.mark.django_db(transaction=True)
def test_scanner_capped_last_period_is_uncapped_after_the_period_resets() -> None:
    # The cap is per billing period: a scanner that went dark last period resumes on the first
    # tick of the new one, still collecting into the same scanner.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    last_period = dt.datetime.now(dt.UTC) - dt.timedelta(days=40)
    ReplayObservation.objects.filter(scanner=scanner).update(created_at=last_period)
    ReplayObservationUsage.objects.filter(scanner_id=scanner.id).update(observation_created_at=last_period)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is False
    mock_notify.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_check_scanner_budget_notifies_again_after_period_rolls_over() -> None:
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    prior_period = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(limit_notified_period_start=prior_period)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is True
    mock_notify.assert_called_once()
    scanner.refresh_from_db()
    assert scanner.sweep_state.limit_notified_period_start is not None
    assert scanner.sweep_state.limit_notified_period_start > prior_period


@pytest.mark.django_db(transaction=True)
def test_limit_notification_excludes_users_denied_on_the_scanner() -> None:
    from posthog.constants import AvailableFeature
    from posthog.models import OrganizationMembership, User

    from products.access_control.backend.models.access_control import AccessControl
    from products.notifications.backend.facade.enums import TargetType

    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    organization = scanner.team.organization
    organization.available_product_features = [
        {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
    ]
    organization.save()
    allowed = User.objects.create_and_join(organization, "allowed@posthog.com", "testtest")
    denied = User.objects.create_and_join(organization, "denied@posthog.com", "testtest")
    AccessControl.objects.create(
        team=scanner.team,
        resource="replay_scanner",
        resource_id=str(scanner.id),
        access_level="none",
        organization_member=OrganizationMembership.objects.get(user=denied, organization=organization),
    )

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    mock_notify.assert_called_once()
    data = mock_notify.call_args[0][0]
    assert data.resource_type == "replay_scanner"
    assert data.resource_id == str(scanner.id)
    recipients = data.resolver.resolve(TargetType.TEAM, str(scanner.team_id), scanner.team_id)
    assert allowed.id in recipients
    assert denied.id not in recipients


@pytest.mark.django_db(transaction=True)
def test_limit_notification_is_delivered_end_to_end() -> None:
    # Everything real except the remote feature flag and Kafka: mock-only coverage let the
    # whole delivery path regress invisibly.
    from posthog.models import User

    from products.notifications.backend.facade.testing import stored_notification_for_resource

    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    member = User.objects.create_and_join(scanner.team.organization, "member@posthog.com", "testtest")

    with (
        patch("products.notifications.backend.logic.posthoganalytics.feature_enabled", return_value=True),
        patch("products.notifications.backend.logic._publish_to_kafka"),
    ):
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is True
    event = stored_notification_for_resource(resource_type="replay_scanner", resource_id=str(scanner.id))
    assert member.id in event.resolved_user_ids
    assert event.source_url == f"/project/{scanner.team.project_id}/replay-vision/{scanner.id}"
    assert scanner.name in event.title


@pytest.mark.django_db(transaction=True)
def test_failed_send_returns_the_notification_to_the_next_tick() -> None:
    # A transient pipeline outage must delay the period's one notification, not consume it.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)

    with patch(
        "products.notifications.backend.facade.api.create_notification", side_effect=RuntimeError("pipeline down")
    ):
        check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert scanner.sweep_state.limit_notified_period_start is None
    # Pausing would remove the schedule, and with it the tick that retries the notification.
    assert scanner.sweep_state.sweep_paused_until is None

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    mock_notify.assert_called_once()
    scanner.refresh_from_db()
    assert scanner.sweep_state.limit_notified_period_start is not None


@pytest.mark.django_db(transaction=True)
def test_raising_the_limit_rearms_the_notification_for_the_same_period() -> None:
    # Editing the limit clears the stamp (see the serializer), so hitting the raised limit later in
    # the same period notifies again instead of staying silent until the next period.
    limit = 20 * _OBSERVATION_CREDITS
    scanner = _make_scanner(credit_limit=limit)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))
    mock_notify.assert_called_once()

    # The user raises the limit; the serializer clears the stamp alongside.
    ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=2 * limit)
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(limit_notified_period_start=None)
    seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)

    with patch("products.notifications.backend.facade.api.create_notification") as mock_notify:
        output = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.capped is True
    mock_notify.assert_called_once()


@pytest.mark.parametrize(
    "reason, pause_over, expect_skipped_window",
    [
        (SweepPauseReason.CREDIT_LIMIT, True, True),
        (SweepPauseReason.EXPERIMENT_NOT_RUNNING, True, False),
        (SweepPauseReason.FILTER_ERROR, True, False),
        (SweepPauseReason.NO_PRINCIPAL, True, False),
        (SweepPauseReason.CREDIT_LIMIT, False, False),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_first_sweep_after_a_pause_skips_the_window_only_where_blocked_ticks_used_to(
    reason: SweepPauseReason, pause_over: bool, expect_skipped_window: bool
) -> None:
    scanner = _make_scanner()
    stale = timezone.now() - dt.timedelta(hours=5)
    paused_until = timezone.now() + (dt.timedelta(minutes=-1) if pause_over else dt.timedelta(hours=1))
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
        last_swept_at=stale, deep_swept_through=stale, sweep_pause_reason=reason, sweep_paused_until=paused_until
    )

    with _patched_queries() as (MockQuery, _):
        find_scanner_candidates(FindScannerCandidatesInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    swept_from = MockQuery.call_args.kwargs["last_swept_at"]
    if expect_skipped_window:
        assert swept_from > timezone.now() - SETTLE_INTERVAL - dt.timedelta(minutes=1)
    else:
        assert swept_from == stale
    scanner.refresh_from_db()
    assert scanner.sweep_state.sweep_pause_reason == ("" if pause_over else reason)


# sweep_scanner_tick_activity


@pytest.mark.parametrize("found", [False, True])
@pytest.mark.django_db(transaction=True)
def test_sweep_tick_advances_the_watermark_only_when_it_has_nothing_to_dispatch(found: bool) -> None:
    scanner = _make_scanner()
    before = scanner.sweep_state.last_swept_at
    candidate = CandidateSession(session_id="sess-a", session_end=before + dt.timedelta(minutes=1))

    with _patched_queries() as (MockQuery, _):
        MockQuery.return_value.run.return_value = [candidate] if found else []
        MockQuery.return_value.settle_cutoff = before + dt.timedelta(minutes=5)
        output = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert (scanner.sweep_state.last_found_candidates_at is not None) is found
    if found:
        assert output.dispatch is not None
        assert [c.session_id for c in output.dispatch.candidates] == ["sess-a"]
        assert scanner.sweep_state.last_swept_at == before
    else:
        assert output.dispatch is None
        assert scanner.sweep_state.last_swept_at == before + dt.timedelta(minutes=5)


@pytest.mark.parametrize(
    "gate", ["capped", "in_flight_full", "budget_check_fails", "in_flight_count_fails", "in_flight_partial"]
)
@pytest.mark.django_db(transaction=True)
def test_sweep_tick_gates_the_candidate_query(gate: str) -> None:
    # In-flight rows reserve credits, so the partial case needs a limit they cannot reach.
    credits = 1_000 if gate == "in_flight_partial" else 20
    scanner = _make_scanner(credit_limit=credits * _OBSERVATION_CREDITS)
    if gate == "capped":
        seed_scanner_spend(scanner, _OBSERVATION_CREDITS, observations=20)
    elif gate == "in_flight_full":
        _seed_in_flight_observations(scanner, count=MAX_IN_FLIGHT_APPLIES_PER_SCANNER)
    elif gate == "in_flight_partial":
        _seed_in_flight_observations(
            scanner, count=MAX_IN_FLIGHT_APPLIES_PER_SCANNER - ON_DEMAND_RESERVED_SCANNER_SLOTS - 10
        )

    with (
        _patched_queries() as (MockQuery, _),
        unsynced_allowance(credit_limit=1_000_000),
        patch(
            "products.replay_vision.backend.temporal.activities.sweep_scanner_tick.check_scanner_budget",
            side_effect=RuntimeError("db down") if gate == "budget_check_fails" else check_scanner_budget,
        ),
        patch(
            "products.replay_vision.backend.temporal.activities.sweep_scanner_tick.count_in_flight_applies",
            side_effect=RuntimeError("db down") if gate == "in_flight_count_fails" else count_in_flight_applies,
        ),
    ):
        output = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert output.dispatch is None
    assert MockQuery.return_value.run_batch.called is (gate in ("budget_check_fails", "in_flight_partial"))
    if gate == "in_flight_partial":
        assert MockQuery.call_args.kwargs["candidate_limit"] == 10


@pytest.mark.django_db(transaction=True)
def test_sweep_ticks_racing_on_one_team_admit_no_more_than_the_team_headroom() -> None:
    busy = _make_scanner()
    first = _make_scanner(team=busy.team, name="first")
    second = _make_scanner(team=busy.team, name="second")
    get_client().delete(_team_key(busy.team_id), *(_scanner_key(s.id) for s in (busy, first, second)))
    team_headroom = 5
    _seed_in_flight_observations(
        busy, count=MAX_IN_FLIGHT_APPLIES_PER_TEAM - ON_DEMAND_RESERVED_TEAM_SLOTS - team_headroom
    )
    start = timezone.now() - dt.timedelta(hours=1)
    batch = [CandidateSession(session_id=f"sess-{i}", session_end=start + dt.timedelta(minutes=i)) for i in range(5)]

    with _patched_queries() as (MockQuery, _), unsynced_allowance(credit_limit=1_000_000):
        MockQuery.return_value.run.return_value = batch[:3]
        first_tick = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=first.id, team_id=first.team_id))
        MockQuery.return_value.run.return_value = batch
        second_tick = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=second.id, team_id=second.team_id))

    assert first_tick.dispatch is not None and second_tick.dispatch is not None
    assert len(first_tick.dispatch.candidates) == 3
    assert [c.session_id for c in second_tick.dispatch.candidates] == ["sess-0", "sess-1"]
    # The refused tail sits past the watermark the workflow will advance to, so the next tick finds it.
    assert (second_tick.dispatch.keyset_end, second_tick.dispatch.keyset_session_id) == (batch[1].session_end, "sess-1")


@pytest.mark.django_db(transaction=True)
def test_priming_asks_only_for_what_rows_and_pending_dispatches_leave() -> None:
    scanner = _make_scanner(name="unprimed", primed_at=None)
    get_client().delete(_team_key(scanner.team_id), _scanner_key(scanner.id))
    _seed_in_flight_observations(scanner, count=1)
    assert try_claim_enqueue_slot(
        team_id=scanner.team_id,
        scanner_id=scanner.id,
        workflow_id="dispatched-without-a-row-yet",
        team_in_flight_rows=1,
        scanner_in_flight_rows=1,
        scheduled=True,
    )

    with _patched_queries() as (_, MockPriming), unsynced_allowance(credit_limit=1_000_000):
        MockPriming.return_value.run.return_value = []
        sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert MockPriming.call_args.kwargs["candidate_limit"] == PRIMING_SCAN_SESSIONS - 2


@pytest.mark.parametrize("race", ["rival_takes_last_slot", "recount_fails", "none", "already_scanned_in_full"])
@pytest.mark.django_db(transaction=True)
def test_priming_refused_by_a_racing_claim_stays_armed(race: str) -> None:
    busy = _make_scanner()
    rival = _make_scanner(team=busy.team, name="rival")
    scanner = _make_scanner(team=busy.team, name="unprimed", primed_at=None)
    get_client().delete(_team_key(busy.team_id), *(_scanner_key(s.id) for s in (busy, rival, scanner)))
    seeded = MAX_IN_FLIGHT_APPLIES_PER_TEAM - ON_DEMAND_RESERVED_TEAM_SLOTS - 1
    _seed_in_flight_observations(busy, count=seeded)
    if race == "already_scanned_in_full":
        # Earlier re-armed passes already spent the whole priming allowance on this scanner.
        ReplayObservation.objects.bulk_create(
            ReplayObservation(
                scanner=scanner,
                team=scanner.team,
                session_id=f"primed-{i}",
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_snapshot=snapshot_for(scanner),
                triggered_by=ObservationTrigger.SCHEDULE,
            )
            for i in range(PRIMING_SCAN_SESSIONS)
        )
    prime = CandidateSession(session_id="prime-a", session_end=timezone.now() - dt.timedelta(hours=1))

    def priming_query() -> list[CandidateSession]:
        if race == "rival_takes_last_slot":
            assert try_claim_enqueue_slot(
                team_id=busy.team_id,
                scanner_id=rival.id,
                workflow_id="rival-dispatch",
                team_in_flight_rows=seeded,
                scanner_in_flight_rows=0,
                scheduled=True,
            )
        return [prime]

    with (
        _patched_queries() as (_, MockPriming),
        unsynced_allowance(credit_limit=1_000_000),
        patch(f"{_TICK}.count_in_flight_rows", side_effect=RuntimeError("db down"))
        if race == "recount_fails"
        else nullcontext(),
    ):
        MockPriming.return_value.run.side_effect = priming_query
        tick = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    if race == "none":
        assert tick.dispatch is not None
        assert [c.session_id for c in tick.dispatch.priming_candidates] == ["prime-a"]
        assert scanner.sweep_state.primed_at is not None
    elif race == "already_scanned_in_full":
        assert tick.dispatch is None
        assert scanner.sweep_state.primed_at is not None
    else:
        assert tick.dispatch is None
        assert scanner.sweep_state.primed_at is None


@pytest.mark.django_db(transaction=True)
def test_priming_partly_refused_by_a_racing_claim_retries_only_the_refused_rest() -> None:
    busy = _make_scanner()
    rival = _make_scanner(team=busy.team, name="rival")
    scanner = _make_scanner(team=busy.team, name="unprimed", primed_at=None)
    keys = (_team_key(busy.team_id), *(_scanner_key(s.id) for s in (busy, rival, scanner)))
    get_client().delete(*keys)
    seeded = MAX_IN_FLIGHT_APPLIES_PER_TEAM - ON_DEMAND_RESERVED_TEAM_SLOTS - 2
    _seed_in_flight_observations(busy, count=seeded)
    primes = [
        CandidateSession(session_id=f"prime-{i}", session_end=timezone.now() - dt.timedelta(hours=i + 1))
        for i in range(2)
    ]

    def priming_query() -> list[CandidateSession]:
        # Applies the exclusion before the limit and returns freshest first, as ClickHouse does.
        kwargs = MockPriming.call_args.kwargs
        excluded = set(kwargs.get("exclude_session_ids") or [])
        return [c for c in primes if c.session_id not in excluded][: kwargs["candidate_limit"]]

    def rival_takes_a_slot() -> list[CandidateSession]:
        assert try_claim_enqueue_slot(
            team_id=busy.team_id,
            scanner_id=rival.id,
            workflow_id="rival-dispatch",
            team_in_flight_rows=seeded,
            scanner_in_flight_rows=0,
            scheduled=True,
        )
        return priming_query()

    with _patched_queries() as (_, MockPriming), unsynced_allowance(credit_limit=1_000_000):
        MockPriming.return_value.run.side_effect = rival_takes_a_slot
        first = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

        scanner.refresh_from_db()
        assert first.dispatch is not None
        assert [c.session_id for c in first.dispatch.priming_candidates] == ["prime-0"]
        assert scanner.sweep_state.primed_at is None

        # The admitted child persisted its row and the claims decayed, so the next tick sees one free slot.
        ReplayObservation.objects.create(
            scanner=scanner,
            team=scanner.team,
            session_id="prime-0",
            status=ObservationStatus.PENDING,
            scanner_snapshot=snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        get_client().delete(*keys)
        MockPriming.return_value.run.side_effect = priming_query
        second = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    scanner.refresh_from_db()
    assert second.dispatch is not None
    assert [c.session_id for c in second.dispatch.priming_candidates] == ["prime-1"]
    assert scanner.sweep_state.primed_at is not None


@pytest.mark.parametrize(
    "headroom, expected_deep, expected_deep_through",
    [
        (3, ["deep-0"], "deep-0"),
        (1, [], None),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_sweep_tick_stops_the_deep_watermark_at_the_admitted_prefix(
    headroom: int, expected_deep: list[str], expected_deep_through: str | None
) -> None:
    scanner = _make_scanner()
    get_client().delete(_team_key(scanner.team_id), _scanner_key(scanner.id))
    _seed_in_flight_observations(scanner, count=_SCANNER_SCHEDULED_CAP - headroom)
    start = timezone.now() - dt.timedelta(days=2)
    fast = [
        CandidateSessionPayload(session_id=f"fast-{i}", session_end=start + dt.timedelta(hours=i)) for i in range(2)
    ]
    deep = [
        CandidateSessionPayload(session_id=f"deep-{i}", session_end=start + dt.timedelta(minutes=i)) for i in range(3)
    ]
    found = FindScannerCandidatesOutput(
        candidates=fast,
        saturated=False,
        keyset_end=fast[-1].session_end,
        keyset_session_id=fast[-1].session_id,
        deep_candidates=deep,
        deep_swept_through=timezone.now(),
        deep_keyset_session_id="",
    )

    with patch(f"{_TICK}.find_scanner_candidates", return_value=found), unsynced_allowance(credit_limit=1_000_000):
        tick = sweep_scanner_tick_activity(SweepScannerInputs(scanner_id=scanner.id, team_id=scanner.team_id))

    assert tick.dispatch is not None
    assert [c.session_id for c in tick.dispatch.deep_candidates] == expected_deep
    by_id = {c.session_id: c.session_end for c in deep}
    assert tick.dispatch.deep_swept_through == (by_id[expected_deep_through] if expected_deep_through else None)
    assert tick.dispatch.deep_keyset_session_id == (expected_deep_through or "")


_SCANNER_SCHEDULED_CAP = MAX_IN_FLIGHT_APPLIES_PER_SCANNER - ON_DEMAND_RESERVED_SCANNER_SLOTS
_TEAM_SCHEDULED_CAP = MAX_IN_FLIGHT_APPLIES_PER_TEAM - ON_DEMAND_RESERVED_TEAM_SLOTS


@pytest.mark.parametrize(
    "scanner_in_flight, team_in_flight, expected_headroom",
    [
        pytest.param(MAX_IN_FLIGHT_APPLIES_PER_SCANNER + 10, 0, 0, id="over_the_scanner_cap"),
        pytest.param(0, MAX_IN_FLIGHT_APPLIES_PER_TEAM, 0, id="at_the_team_cap"),
        pytest.param(_SCANNER_SCHEDULED_CAP, 0, 0, id="at_the_scanner_on_demand_reserve"),
        pytest.param(0, _TEAM_SCHEDULED_CAP, 0, id="at_the_team_on_demand_reserve"),
        pytest.param(_SCANNER_SCHEDULED_CAP - 10, 0, 10, id="partial_scanner_headroom"),
        pytest.param(0, _TEAM_SCHEDULED_CAP - 5, 5, id="team_cap_binds"),
        pytest.param(0, 0, _SCANNER_SCHEDULED_CAP, id="idle"),
    ],
)
def test_in_flight_headroom_takes_the_tighter_cap_minus_the_on_demand_reserve(
    scanner_in_flight: int, team_in_flight: int, expected_headroom: int
) -> None:
    in_flight = InFlight(team=team_in_flight, scanner=scanner_in_flight)
    assert max(0, in_flight_headroom(in_flight, scheduled=True)) == expected_headroom


# SweepScannerWorkflow (mocked-Temporal)


class _SweepMocks:
    def __init__(
        self,
        *,
        activity_results: dict[Any, Any] | None = None,
        child_errors_for_ids: dict[str, Exception] | None = None,
    ) -> None:
        self.activity_results = activity_results or {}
        self.child_errors_for_ids = child_errors_for_ids or {}
        self.activity_calls: list[tuple[Any, Any]] = []
        self.child_calls: list[dict[str, Any]] = []

    async def execute_activity(self, activity_fn: Any, activity_input: Any, **_: Any) -> Any:
        self.activity_calls.append((activity_fn, activity_input))
        result = self.activity_results.get(activity_fn)
        if isinstance(result, Exception):
            raise result
        return result

    async def start_child_workflow(self, *args: Any, **kwargs: Any) -> Any:
        wid = kwargs.get("id")
        self.child_calls.append({"args": args, "kwargs": kwargs, "id": wid})
        if wid is not None and wid in self.child_errors_for_ids:
            raise self.child_errors_for_ids[wid]
        return MagicMock()


def _build_payload(session_id: str, ts: dt.datetime) -> CandidateSessionPayload:
    return CandidateSessionPayload(session_id=session_id, session_end=ts)


def _tick(**dispatch: Any) -> SweepScannerTickOutput:
    return SweepScannerTickOutput(dispatch=FindScannerCandidatesOutput(**dispatch))


def _sweep_inputs() -> SweepScannerInputs:
    return SweepScannerInputs(scanner_id=uuid.uuid4(), team_id=42)


async def _run_sweep(mocks: _SweepMocks, inputs: SweepScannerInputs | None = None) -> None:
    with (
        patch("temporalio.workflow.execute_activity", side_effect=mocks.execute_activity),
        patch("temporalio.workflow.start_child_workflow", side_effect=mocks.start_child_workflow),
    ):
        await SweepScannerWorkflow().run(inputs or _sweep_inputs())


@pytest.mark.asyncio
async def test_batch_dispatches_and_advances_to_the_keyset_end() -> None:
    candidates = [
        _build_payload("sess-a", dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC)),
        _build_payload("sess-b", dt.datetime(2026, 5, 1, 10, 5, 0, tzinfo=dt.UTC)),
    ]
    # Exclusion dropped the batch's last fetched row, so the keyset sits ahead of the last candidate.
    keyset_end = dt.datetime(2026, 5, 1, 10, 9, 0, tzinfo=dt.UTC)
    mocks = _SweepMocks(
        activity_results={
            sweep_scanner_tick_activity: _tick(
                candidates=candidates, saturated=False, keyset_end=keyset_end, keyset_session_id="sess-c"
            ),
        }
    )
    inputs = _sweep_inputs()

    await _run_sweep(mocks, inputs)

    assert len(mocks.child_calls) == 2
    assert mocks.child_calls[0]["id"] == f"replay-vision-apply-scanner-{inputs.scanner_id}-sess-a"
    # Each child is stamped with the scanner id so the in-flight count can find it.
    child_attrs = mocks.child_calls[0]["kwargs"]["search_attributes"]
    assert any(p.key.name == "PostHogScannerId" and p.value == str(inputs.scanner_id) for p in child_attrs)
    advance_call = next(call for fn, call in mocks.activity_calls if fn == advance_scanner_watermark_activity)
    assert advance_call.new_last_swept_at == keyset_end
    assert advance_call.new_last_seen_session_id == "sess-c"


@pytest.mark.asyncio
async def test_deep_candidates_dispatch_alongside_fast_and_forward_deep_watermark() -> None:
    deep_horizon = dt.datetime(2026, 5, 1, 9, 0, 0, tzinfo=dt.UTC)
    fast = [_build_payload("sess-a", dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC))]
    deep = [_build_payload("deep-a", dt.datetime(2026, 5, 1, 4, 0, 0, tzinfo=dt.UTC))]
    mocks = _SweepMocks(
        activity_results={
            sweep_scanner_tick_activity: _tick(
                candidates=fast,
                saturated=False,
                keyset_end=fast[-1].session_end,
                keyset_session_id=fast[-1].session_id,
                deep_candidates=deep,
                deep_swept_through=deep_horizon,
            ),
        }
    )
    inputs = _sweep_inputs()

    await _run_sweep(mocks, inputs)

    dispatched = {c["id"] for c in mocks.child_calls}
    assert dispatched == {
        f"replay-vision-apply-scanner-{inputs.scanner_id}-sess-a",
        f"replay-vision-apply-scanner-{inputs.scanner_id}-deep-a",
    }
    advance_call = next(call for fn, call in mocks.activity_calls if fn == advance_scanner_watermark_activity)
    # Deep candidates never drive the fast watermark — their session_end predates it.
    assert advance_call.new_last_swept_at == fast[-1].session_end
    assert advance_call.new_last_deep_swept_at == deep_horizon


@pytest.mark.asyncio
async def test_deep_candidates_dispatch_even_when_fast_batch_is_empty() -> None:
    horizon = dt.datetime(2026, 5, 1, 11, 0, 0, tzinfo=dt.UTC)
    deep_horizon = dt.datetime(2026, 5, 1, 9, 0, 0, tzinfo=dt.UTC)
    deep = [_build_payload("deep-a", dt.datetime(2026, 5, 1, 4, 0, 0, tzinfo=dt.UTC))]
    mocks = _SweepMocks(
        activity_results={
            sweep_scanner_tick_activity: _tick(
                candidates=[],
                saturated=False,
                swept_through=horizon,
                deep_candidates=deep,
                deep_swept_through=deep_horizon,
            ),
        }
    )
    inputs = _sweep_inputs()

    await _run_sweep(mocks, inputs)

    assert [c["id"] for c in mocks.child_calls] == [f"replay-vision-apply-scanner-{inputs.scanner_id}-deep-a"]
    advance_call = next(call for fn, call in mocks.activity_calls if fn == advance_scanner_watermark_activity)
    assert advance_call.new_last_swept_at == horizon
    assert advance_call.new_last_deep_swept_at == deep_horizon


@pytest.mark.asyncio
async def test_already_started_child_is_silently_skipped() -> None:
    candidates = [
        _build_payload("sess-a", dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC)),
        _build_payload("sess-b", dt.datetime(2026, 5, 1, 10, 5, 0, tzinfo=dt.UTC)),
    ]
    inputs = _sweep_inputs()
    already_started_id = f"replay-vision-apply-scanner-{inputs.scanner_id}-sess-a"
    mocks = _SweepMocks(
        activity_results={
            sweep_scanner_tick_activity: _tick(
                candidates=candidates,
                saturated=False,
                keyset_end=candidates[-1].session_end,
                keyset_session_id=candidates[-1].session_id,
            ),
        },
        child_errors_for_ids={
            already_started_id: WorkflowAlreadyStartedError(workflow_id=already_started_id, workflow_type="x"),
        },
    )

    await _run_sweep(mocks, inputs)

    advance_calls = [call for fn, call in mocks.activity_calls if fn == advance_scanner_watermark_activity]
    assert len(advance_calls) == 1


@pytest.mark.asyncio
async def test_child_start_failure_propagates_and_skips_advance() -> None:
    candidates = [_build_payload("sess-a", dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC))]
    inputs = _sweep_inputs()
    failed_id = f"replay-vision-apply-scanner-{inputs.scanner_id}-sess-a"
    mocks = _SweepMocks(
        activity_results={
            sweep_scanner_tick_activity: _tick(candidates=candidates, saturated=False),
        },
        child_errors_for_ids={failed_id: RuntimeError("temporal outage")},
    )

    with pytest.raises(RuntimeError, match="temporal outage"):
        await _run_sweep(mocks, inputs)

    assert [call for fn, call in mocks.activity_calls if fn == advance_scanner_watermark_activity] == []


@pytest.mark.parametrize("found", [False, True])
@pytest.mark.asyncio
async def test_single_activity_tick_dispatches_only_what_the_activity_hands_back(found: bool) -> None:
    keyset_end = dt.datetime(2026, 5, 1, 10, 0, 0, tzinfo=dt.UTC)
    dispatch = FindScannerCandidatesOutput(
        candidates=[_build_payload("sess-a", keyset_end)],
        saturated=False,
        keyset_end=keyset_end,
        keyset_session_id="sess-a",
    )
    mocks = _SweepMocks(
        activity_results={sweep_scanner_tick_activity: SweepScannerTickOutput(dispatch=dispatch if found else None)}
    )

    await _run_sweep(mocks)

    called = [fn for fn, _ in mocks.activity_calls]
    if found:
        assert len(mocks.child_calls) == 1
        assert called == [sweep_scanner_tick_activity, advance_scanner_watermark_activity]
        assert mocks.activity_calls[-1][1].new_last_swept_at == keyset_end
    else:
        assert called == [sweep_scanner_tick_activity]
        assert mocks.child_calls == []
