import uuid
import random
from dataclasses import replace
from datetime import timedelta

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.utils import timezone

import pytest_asyncio
from asgiref.sync import sync_to_async

from posthog.models import Organization, Team
from posthog.models.scoping import team_scope
from posthog.sync import database_sync_to_async
from posthog.test.cascade_delete import delete_skipping_empty_tables

from products.signals.backend.agent_runtime import DEFAULT_RUNTIME
from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import Dismissal, PullRequestLink, RelatedTo, ReportLink, SourceIssue
from products.signals.backend.daily_limit import DailyReportLimitGate
from products.signals.backend.enums import ReportLinkKind, SignalSourceProduct, SignalSourceType
from products.signals.backend.models import (
    SignalEmissionRecord,
    SignalReport,
    SignalReportArtefact,
    SignalReportMonitoringAttempt,
    SignalReportPullRequest,
    SignalSpend,
)
from products.signals.backend.report_merge import MERGE_DISMISSAL_REASON
from products.signals.backend.source_issues import open_report_for_source_issue, source_issues_by_report
from products.signals.backend.spend import complete_signal_pipeline, finish_report_spend, record_llm_spend
from products.signals.backend.temporal.agentic.select_repository import (
    SelectRepositoryInput,
    select_repository_activity,
)
from products.signals.backend.temporal.grouping import (
    WEIGHT_THRESHOLD,
    AssignAndEmitSignalInput,
    MatchSignalToReportInput,
    SpecificityResult,
    VerifyMatchSpecificityInput,
    assign_and_emit_signal_activity,
    match_signal_to_report_activity,
    verify_match_specificity_activity,
)
from products.signals.backend.temporal.signal_queries import SourceSignalMatch
from products.signals.backend.temporal.summary import MarkReportInProgressInput, mark_report_in_progress_activity
from products.signals.backend.temporal.types import (
    ExistingReportMatch,
    MatchedMetadata,
    NewReportMatch,
    NoMatchMetadata,
    next_research_bucket,
)

GROUPING_MODULE_PATH = "products.signals.backend.temporal.grouping"


@pytest_asyncio.fixture
async def aorganization():
    organization = await sync_to_async(Organization.objects.create)(
        name=f"SignalsAssignOrg-{random.randint(1, 99999)}",
    )
    yield organization
    await sync_to_async(delete_skipping_empty_tables)(organization)


@pytest_asyncio.fixture
async def ateam(aorganization):
    team = await sync_to_async(Team.objects.create)(
        organization=aorganization,
        name=f"SignalsAssignTeam-{random.randint(1, 99999)}",
    )
    yield team
    await sync_to_async(delete_skipping_empty_tables)(team)


@pytest.fixture(autouse=True)
def patch_side_effects():
    """Mock only the external side effects (Kafka, analytics, ClickHouse). The Postgres state
    machine is the SUT and is exercised against a real DB."""
    with (
        patch("posthog.temporal.common.client.async_connect", new=AsyncMock(return_value=AsyncMock())) as connect_mock,
        patch(f"{GROUPING_MODULE_PATH}.emit_embedding_request") as emit_mock,
        patch(f"{GROUPING_MODULE_PATH}.posthoganalytics.capture") as capture_mock,
        patch(f"{GROUPING_MODULE_PATH}.soft_delete_report_signals") as soft_delete_mock,
    ):
        yield {
            "emit": emit_mock,
            "capture": capture_mock,
            "soft_delete": soft_delete_mock,
            "temporal": connect_mock.return_value,
        }


def _existing_match(report_id: str, *, source_synced: bool = False) -> ExistingReportMatch:
    return ExistingReportMatch(
        report_id=report_id,
        match_metadata=MatchedMetadata(
            parent_signal_id=str(uuid.uuid4()),
            match_query="test query",
            reason="similar content",
        ),
        source_synced=source_synced,
    )


def _new_match(title: str = "Test title", summary: str = "Test summary") -> NewReportMatch:
    return NewReportMatch(
        title=title,
        summary=summary,
        match_metadata=NoMatchMetadata(reason="no matching candidates"),
    )


def _build_input(
    team_id: int,
    match_result: ExistingReportMatch | NewReportMatch,
    weight: float = 0.5,
    source_product: str = "conversations",
) -> AssignAndEmitSignalInput:
    return AssignAndEmitSignalInput(
        team_id=team_id,
        signal_id=str(uuid.uuid4()),
        description="A test signal description",
        weight=weight,
        source_product=source_product,
        source_type="ticket",
        source_id=f"src-{uuid.uuid4()}",
        extra={},
        embedding=[0.0] * 1536,
        match_result=match_result,
    )


async def _monitoring_input(team: Team) -> AssignAndEmitSignalInput:
    now = timezone.now()
    report = await SignalReport.objects.acreate(
        team=team, status="closed", title="Checkout recovery", monitoring_started_at=now
    )
    attempt = await SignalReportMonitoringAttempt.objects.for_team(team.id).acreate(
        team=team, report=report, monitoring_started_at=now, research_requested_at=now
    )
    signal = _build_input(team.id, _new_match(), weight=1.0, source_product=SignalSourceProduct.SIGNALS_CHECK)
    signal.source_type = SignalSourceType.MONITORING_UNRESOLVED
    signal.source_id = str(attempt.id)
    signal.extra = {"report_id": str(report.id), "attempt_id": str(attempt.id)}
    signal.sync_with_source = True
    return signal


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("existing_count", [None, 0, 4])
@pytest.mark.parametrize("exempt_origin", [False, True])
async def test_monitoring_signal_uses_normal_grouping_and_billing(
    ateam: Team, patch_side_effects, existing_count: int | None, exempt_origin: bool
) -> None:
    signal = await _monitoring_input(ateam)
    exemption = SignalReport.BillingExemptReason.POSTHOG_HEALTH_CHECK if exempt_origin else None
    await SignalReport.objects.filter(team=ateam, id=signal.extra["report_id"]).aupdate(billing_exempt_reason=exemption)
    if existing_count is not None:
        target = await SignalReport.objects.acreate(
            team=ateam,
            status="ready",
            signal_count=existing_count,
            signals_researched=existing_count,
            billing_exempt_reason=SignalReport.BillingExemptReason.POSTHOG_SYSTEM,
        )
        signal.match_result = _existing_match(str(target.id))
    with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
        result = await assign_and_emit_signal_activity(signal)
    successor = await SignalReport.objects.aget(team=ateam, id=result.report_id)
    assert successor.billing_exempt_reason == (
        exemption if existing_count is None else SignalReport.BillingExemptReason.POSTHOG_SYSTEM
    )
    assert successor.signal_count == (existing_count or 0) + 1
    assert result.promoted is (existing_count != 4)
    assert await SignalReportArtefact.objects.filter(
        team=ateam, report_id=successor.id, type="report_link", link_target_id=signal.extra["report_id"]
    ).aexists()
    assert await SignalReport.objects.filter(team=ateam, id=signal.extra["report_id"], status="closed").aexists()


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("change", ["ready", "resolved", "suppressed", "new_attempt", "disabled", "wrong_report"])
async def test_stale_monitoring_signal_cannot_attach_to_a_changed_report(ateam: Team, change: str) -> None:
    signal = await _monitoring_input(ateam)
    if change == "new_attempt":
        await SignalReport.objects.filter(team=ateam, id=signal.extra["report_id"]).aupdate(
            monitoring_started_at=timezone.now() + timedelta(hours=1)
        )
    elif change == "wrong_report":
        signal.extra["report_id"] = str(uuid.uuid4())
    elif change != "disabled":
        await SignalReport.objects.filter(team=ateam, id=signal.extra["report_id"]).aupdate(status=change)
    with patch(
        "products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=change != "disabled"
    ):
        with pytest.raises(ValueError, match="no longer current"):
            await assign_and_emit_signal_activity(signal)
    assert await SignalReport.objects.filter(team=ateam).acount() == 1


# ---------------------------------------------------------------------------
# Happy path: new POTENTIAL report from NewReportMatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_new_match_creates_potential_report_below_threshold(ateam, patch_side_effects):
    """A first signal below weight threshold creates a POTENTIAL report, not promoted yet."""
    input_ = _build_input(ateam.id, _new_match(), weight=WEIGHT_THRESHOLD * 0.5)

    await database_sync_to_async(record_llm_spend)(
        token_cost_microusd=123_456,
        team_id=ateam.id,
        signal_id=input_.signal_id,
        stage="actionability",
    )
    result = await assign_and_emit_signal_activity(input_)
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["total_spend"] == 12.3456
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["spend_accounting_failed_stages"] == []
    patch_side_effects["temporal"].start_workflow.assert_not_called()

    assert result.promoted is False
    report = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert report.status == SignalReport.Status.POTENTIAL
    assert report.total_weight == pytest.approx(WEIGHT_THRESHOLD * 0.5)
    assert report.signal_count == 1
    assert report.promoted_at is None


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_new_match_creates_and_immediately_promotes_when_above_threshold(ateam):
    """A first signal at/above threshold creates a POTENTIAL report and promotes it in one shot."""
    input_ = _build_input(ateam.id, _new_match(), weight=WEIGHT_THRESHOLD)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is True
    report = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert report.status == SignalReport.Status.CANDIDATE
    assert report.promoted_at is not None


# ---------------------------------------------------------------------------
# Billing exemption: PostHog-system signal sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "source_product,expected_reason",
    [
        ("health_checks", SignalReport.BillingExemptReason.POSTHOG_HEALTH_CHECK),
        ("conversations", None),
    ],
)
async def test_new_report_billing_exemption_follows_source_product(ateam, source_product, expected_reason):
    """A report formed from a PostHog-system signal (health checks) is stamped never-billable at
    creation; reports from customer sources stay billable."""
    input_ = _build_input(ateam.id, _new_match(), source_product=source_product)

    result = await assign_and_emit_signal_activity(input_)

    report = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert report.billing_exempt_reason == expected_reason


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_exempt_source_signal_joining_existing_report_never_flips_it(ateam):
    """The exemption is frozen at formation: a health-check signal grouped into a customer-origin
    report must not make that report free (and would silently exempt paid work if it did)."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.POTENTIAL,
        total_weight=0.2,
        signal_count=1,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), source_product="health_checks")

    await assign_and_emit_signal_activity(input_)

    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.billing_exempt_reason is None
    assert refreshed.signal_count == 2


# ---------------------------------------------------------------------------
# Happy path: existing POTENTIAL crossing thresholds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_potential_promotes_when_weight_crosses_threshold(ateam):
    """An existing POTENTIAL report below threshold gets pushed over by the new signal's weight."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.POTENTIAL,
        total_weight=WEIGHT_THRESHOLD * 0.6,
        signal_count=1,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=WEIGHT_THRESHOLD * 0.6)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is True
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.CANDIDATE
    assert refreshed.total_weight == pytest.approx(WEIGHT_THRESHOLD * 1.2)
    assert refreshed.signal_count == 2
    assert refreshed.promoted_at is not None
    assert str(refreshed.triggering_signal_id) == input_.signal_id


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("existing_report", [False, True])
@pytest.mark.parametrize("research_started", [False, True])
async def test_retried_assignment_does_not_count_the_signal_again(
    ateam, patch_side_effects, existing_report, research_started
):
    match: ExistingReportMatch | NewReportMatch = _new_match()
    weight = WEIGHT_THRESHOLD
    if existing_report:
        report = await SignalReport.objects.acreate(
            team=ateam, status=SignalReport.Status.POTENTIAL, total_weight=WEIGHT_THRESHOLD * 0.6, signal_count=1
        )
        match = _existing_match(str(report.id))
        weight = WEIGHT_THRESHOLD * 0.6
    input_ = _build_input(ateam.id, match, weight=weight)

    first = await assign_and_emit_signal_activity(input_)
    if research_started:
        await SignalReport.objects.filter(id=first.report_id).aupdate(status=SignalReport.Status.IN_PROGRESS)
    assigned = await SignalReport.objects.aget(id=first.report_id)
    # The retried batch matches the signal again, and the new match can disagree with the first one.
    second = await assign_and_emit_signal_activity(replace(input_, match_result=_new_match("Another title")))

    retried = await SignalReport.objects.aget(id=first.report_id)
    assert first.promoted is True
    assert second.report_id == first.report_id
    assert second.promoted is not research_started
    assert (retried.signal_count, retried.total_weight, retried.status, retried.promoted_at) == (
        assigned.signal_count,
        assigned.total_weight,
        assigned.status,
        assigned.promoted_at,
    )
    assert await SignalReport.objects.filter(team=ateam).acount() == 1
    assert patch_side_effects["emit"].call_args.kwargs["timestamp"] == first.timestamp
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["report_id"] == first.report_id


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_potential_does_not_promote_below_weight_threshold(ateam):
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.POTENTIAL,
        total_weight=WEIGHT_THRESHOLD * 0.2,
        signal_count=1,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=WEIGHT_THRESHOLD * 0.2)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is False
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.POTENTIAL
    assert refreshed.promoted_at is None


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_potential_does_not_promote_when_signals_at_run_gate_holds(ateam):
    """Snooze gate: even at weight threshold, a POTENTIAL with signals_at_run > signal_count stays put."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.POTENTIAL,
        total_weight=WEIGHT_THRESHOLD,
        signal_count=2,
        signals_at_run=10,  # need 10 signals before re-promoting
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is False
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.POTENTIAL
    assert refreshed.signal_count == 3


# ---------------------------------------------------------------------------
# THE NEW BEHAVIOR — CANDIDATE re-promotion as self-healing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("previous_pass", ["active", "completed", "accounting_failed"])
async def test_candidate_returns_promoted_true_without_changing_status(ateam, previous_pass):
    """A new signal arriving at an already-CANDIDATE report must:
    - return promoted=True so the caller spawns a recovery workflow
    - leave status at CANDIDATE
    - increment weight + signal_count atomically
    """
    original_driver = uuid.uuid4()
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        triggering_signal_id=original_driver,
        status=SignalReport.Status.CANDIDATE,
        total_weight=2.0,
        signal_count=3,
    )
    await database_sync_to_async(record_llm_spend)(
        team_id=ateam.id,
        signal_id=str(original_driver),
        stage="grouping",
        token_cost_microusd=None if previous_pass == "accounting_failed" else 10000,
    )
    if previous_pass != "active":
        await database_sync_to_async(finish_report_spend)(
            team_id=ateam.id, report_id=str(report.id), signal_id=str(original_driver)
        )
    old_spend = await database_sync_to_async(
        lambda: SignalSpend.objects.for_team(ateam.id).filter(signal_id=original_driver).values().get()
    )()
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)
    await database_sync_to_async(record_llm_spend)(
        team_id=ateam.id, signal_id=input_.signal_id, stage="grouping", token_cost_microusd=10_000
    )

    result = await assign_and_emit_signal_activity(input_)
    assert (
        await database_sync_to_async(lambda: SignalSpend.objects.for_team(ateam.id).get(signal_id=input_.signal_id))()
    ).finalized_at is None
    await database_sync_to_async(complete_signal_pipeline)(
        team_id=ateam.id, signal_id=input_.signal_id, report_id=result.report_id
    )

    assert result.promoted is True
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.CANDIDATE
    assert refreshed.total_weight == pytest.approx(2.5)
    assert refreshed.signal_count == 4

    expected_owner = str(original_driver) if previous_pass == "active" else input_.signal_id
    assert str(refreshed.triggering_signal_id) == result.triggering_signal_id == expected_owner
    assert (
        await database_sync_to_async(
            lambda: SignalSpend.objects.for_team(ateam.id).filter(signal_id=original_driver).values().get()
        )()
        == old_spend
    )
    incoming = await database_sync_to_async(
        lambda: SignalSpend.objects.for_team(ateam.id).get(signal_id=input_.signal_id)
    )()
    assert (incoming.finalized_at is None) is (previous_pass != "active")


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_candidate_repromotion_preserves_original_promoted_at(ateam):
    """promoted_at must not be reset on re-promotion of an already-CANDIDATE report — the
    original timestamp is more useful (it reflects when the report first became actionable)."""
    original_promoted_at = timezone.now() - timedelta(hours=2)
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.CANDIDATE,
        total_weight=1.5,
        signal_count=2,
        promoted_at=original_promoted_at,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    await assign_and_emit_signal_activity(input_)

    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.promoted_at == original_promoted_at


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_repeated_signals_to_candidate_never_raise_invalid_transition(ateam):
    """The havoc test: ten signals in a row at the same CANDIDATE report must not raise
    InvalidStatusTransition (which transition_to would, since CANDIDATE -> CANDIDATE has no
    case in the match). All counter increments must persist."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.CANDIDATE,
        total_weight=1.0,
        signal_count=1,
    )

    for _ in range(10):
        input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.1)
        result = await assign_and_emit_signal_activity(input_)
        assert result.promoted is True

    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.CANDIDATE
    assert refreshed.total_weight == pytest.approx(2.0)
    assert refreshed.signal_count == 11


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_candidate_repromotion_does_not_advance_run_count(ateam):
    """run_count is incremented by mark_report_in_progress_activity (CANDIDATE -> IN_PROGRESS),
    NOT by the assign-and-emit gate. Re-promoting an already-CANDIDATE report must not touch it."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.CANDIDATE,
        total_weight=1.5,
        signal_count=2,
        run_count=3,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.run_count == 3
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.run_count == 3


# ---------------------------------------------------------------------------
# Existing re-promotion behaviors — preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_ready_repromotes_to_candidate_on_a_bucket_regardless_of_weight(ateam):
    """Re-research is gated on the signal count reaching the next bucket, not on weight: a tiny
    signal that lands on a bucket still re-promotes, and the transition preserves title/summary."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=1.5,
        signal_count=1,
        run_count=1,
        title="original title",
        summary="original summary",
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.1)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is True
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.CANDIDATE
    assert refreshed.promoted_at is not None
    # title/summary must be preserved through the transition
    assert refreshed.title == "original title"
    assert refreshed.summary == "original summary"


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "report_status,flag_result,recurs",
    [
        (SignalReport.Status.RESOLVED, False, True),
        (SignalReport.Status.CLOSED, False, True),
        (SignalReport.Status.CLOSED, True, True),
        (SignalReport.Status.MONITORING, False, True),
        (SignalReport.Status.MONITORING, RuntimeError("flag service unavailable"), True),
        (SignalReport.Status.MONITORING, True, False),
    ],
)
async def test_resolved_match_spawns_new_report_and_leaves_resolved_untouched(
    ateam: Team, report_status: str, flag_result: bool | Exception, recurs: bool
) -> None:
    resolved = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=report_status,
        total_weight=1.5,
        signal_count=2,
        title="original title",
        summary="original summary",
    )
    input_ = _build_input(ateam.id, _existing_match(str(resolved.id)), weight=WEIGHT_THRESHOLD)

    with patch(
        "products.signals.backend.report_content_gates.feature_enabled_or_false",
        return_value=flag_result if isinstance(flag_result, bool) else False,
        side_effect=flag_result if isinstance(flag_result, Exception) else None,
    ):
        result = await assign_and_emit_signal_activity(input_)

    if not recurs:
        assert result.report_id == str(resolved.id)
        refreshed = await database_sync_to_async(SignalReport.objects.get)(id=resolved.id)
        assert refreshed.status == SignalReport.Status.MONITORING
        assert refreshed.signal_count == 3
        assert refreshed.title == "original title"
        assert refreshed.summary == "original summary"
        return

    # A brand-new report was created, not the resolved one.
    assert result.report_id != str(resolved.id)
    new_report = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert new_report.status == SignalReport.Status.CANDIDATE  # weight at threshold promotes it
    assert new_report.signal_count == 1
    # Placeholder title/summary carried over from the resolved report until research rewrites them.
    assert new_report.title == "original title"
    assert new_report.summary == "original summary"

    new_link = await database_sync_to_async(
        lambda: SignalReportArtefact.objects.get(report=new_report, type=SignalReportArtefact.ArtefactType.REPORT_LINK)
    )()
    assert ReportLink.model_validate_json(new_link.content) == ReportLink(
        kind=ReportLinkKind.RECURRENCE_OF, report_id=str(resolved.id)
    )

    # The resolved report is untouched — not reopened, no new signal counted.
    refreshed_resolved = await database_sync_to_async(SignalReport.objects.get)(id=resolved.id)
    assert refreshed_resolved.status == report_status
    assert refreshed_resolved.signal_count == 2


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("signals_researched", "pr_state", "forks", "inherits"),
    [
        (None, None, True, False),
        (2, None, True, True),
        (None, SignalReportPullRequest.State.CLOSED, True, False),
        (None, SignalReportPullRequest.State.OPEN, False, False),
    ],
)
async def test_failed_match_spawns_one_fork_that_later_signals_join(
    ateam: Team, signals_researched: int | None, pr_state: str | None, forks: bool, inherits: bool
) -> None:
    failed = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.FAILED,
        total_weight=1.5,
        signal_count=2,
        signals_at_run=2 if signals_researched else 0,
        signals_researched=signals_researched,
        title="original title",
        summary="original summary",
    )
    if pr_state is not None:

        def _attach_pr() -> None:
            with team_scope(ateam.id):
                pr = SignalReportPullRequest.objects.create(
                    team_id=ateam.id,
                    repository="owner/repo",
                    number=7,
                    url="https://github.com/owner/repo/pull/7",
                    state=pr_state,
                )
                link = SignalReportArtefact.add_log(
                    team_id=ateam.id,
                    report_id=str(failed.id),
                    content=PullRequestLink(url=pr.url),
                    attribution=ArtefactAttribution.system(),
                )
                link.pull_request = pr
                link.save(update_fields=["pull_request"])

        await database_sync_to_async(_attach_pr)()

    first = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(failed.id)), weight=WEIGHT_THRESHOLD * 0.5)
    )
    second = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(failed.id)), weight=WEIGHT_THRESHOLD * 0.5)
    )

    refreshed_failed = await database_sync_to_async(SignalReport.objects.get)(id=failed.id)
    assert refreshed_failed.status == SignalReport.Status.FAILED
    if not forks:
        assert first.report_id == second.report_id == str(failed.id)
        assert second.promoted is False
        assert refreshed_failed.signal_count == 4
        return

    assert first.report_id == second.report_id != str(failed.id)
    assert refreshed_failed.signal_count == 2
    fork = await database_sync_to_async(SignalReport.objects.get)(id=first.report_id)
    assert fork.signal_count == 2
    assert second.promoted is True
    assert fork.status == SignalReport.Status.CANDIDATE
    assert (fork.title, fork.summary) == (("original title", "original summary") if inherits else ("", ""))
    link = await database_sync_to_async(
        lambda: SignalReportArtefact.objects.get(report=fork, type=SignalReportArtefact.ArtefactType.REPORT_LINK)
    )()
    assert ReportLink.model_validate_json(link.content) == ReportLink(
        kind=ReportLinkKind.RECURRENCE_OF, report_id=str(failed.id)
    )


# ---------------------------------------------------------------------------
# Recurrence after a dismissal that claimed the issue was fixed or left it open
# ---------------------------------------------------------------------------


async def _dismiss(report: SignalReport, reason: str) -> None:
    await database_sync_to_async(SignalReportArtefact.append_dismissal)(
        team_id=report.team_id,
        report_id=str(report.id),
        content=Dismissal(reason=reason),
        attribution=ArtefactAttribution.system(),
    )


async def _suppressed_report(team, reason: str) -> SignalReport:
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=team,
        status=SignalReport.Status.SUPPRESSED,
        total_weight=1.5,
        signal_count=2,
        title="original title",
        summary="original summary",
    )
    await _dismiss(report, reason)
    return report


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reason", "forks"),
    [
        ("already_fixed", True),
        ("fixed_outside_posthog", True),
        ("pr_merged", True),
        ("wrong_repo", True),
        # These reject the report's wording, analysis or routing, or record no verdict, so the issue
        # can still come back as a fresh report.
        ("analysis_wrong", True),
        ("report_unclear", True),
        ("wrong_assignee", True),
        ("no_action_needed", True),
        ("verified_manually", True),
        ("other", True),
        ("inactive", True),
        # Only these say the issue is unwanted.
        ("wontfix_intentional", False),
        ("wontfix_irrelevant", False),
        # A server-written or unknown code keeps the report absorbing rather than guessing.
        ("refunded", False),
    ],
)
@pytest.mark.parametrize("unsafe_parent", [False, True])
async def test_suppressed_report_forks_unless_dismissed_as_unwanted(ateam, reason, forks, unsafe_parent):
    parent = await _suppressed_report(ateam, reason)
    if unsafe_parent:
        await database_sync_to_async(SignalReportArtefact.objects.create)(
            team=ateam,
            report=parent,
            type=SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT,
            content='{"choice": false}',
        )
    input_ = _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)

    result = await assign_and_emit_signal_activity(input_)

    refreshed_parent = await database_sync_to_async(SignalReport.objects.get)(id=parent.id)
    assert refreshed_parent.status == SignalReport.Status.SUPPRESSED
    if not forks:
        assert result.report_id == str(parent.id)
        assert result.promoted is False
        assert refreshed_parent.signal_count == 3
        return

    assert result.report_id != str(parent.id)
    fork = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert fork.status == SignalReport.Status.CANDIDATE  # weight at threshold promotes it
    assert fork.signal_count == 1
    assert (fork.title, fork.summary) == (("", "") if unsafe_parent else ("original title", "original summary"))
    # The parent keeps its verdict and counts nothing: the recurrence lives on the fork.
    assert refreshed_parent.signal_count == 2
    link = await database_sync_to_async(
        lambda: SignalReportArtefact.objects.get(report=fork, type=SignalReportArtefact.ArtefactType.REPORT_LINK)
    )()
    assert ReportLink.model_validate_json(link.content) == ReportLink(
        kind=ReportLinkKind.RECURRENCE_OF, report_id=str(parent.id)
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "reason,corrected,eligible,match_parent,overridden,expected",
    [
        ("wrong_repo", None, "example/website", True, False, None),
        ("wrong_repo", "example/checkout", "example/website", True, False, None),
        ("wrong_repo", "example/checkout", "example/checkout", True, False, "example/checkout"),
        ("already_fixed", None, "example/website", True, False, "example/website"),
        ("wrong_repo", None, "example/website", False, False, "example/website"),
        ("wrong_repo", None, "example/website", True, True, "example/website"),
    ],
)
async def test_recurrence_selection_does_not_reuse_a_rejected_single_repository(
    ateam: Team,
    reason: str,
    corrected: str | None,
    eligible: str,
    match_parent: bool,
    overridden: bool,
    expected: str | None,
) -> None:
    parent = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam, status=SignalReport.Status.SUPPRESSED
    )
    await database_sync_to_async(SignalReportArtefact.append_dismissal)(
        team_id=ateam.id,
        report_id=str(parent.id),
        content=Dismissal(reason=reason, selected_repository="Example/Website", corrected_repository=corrected),
        attribution=ArtefactAttribution.system(),
    )
    assigned = await assign_and_emit_signal_activity(
        _build_input(
            ateam.id, _existing_match(str(parent.id)) if match_parent else _new_match(), weight=WEIGHT_THRESHOLD
        )
    )
    assert assigned.report_id != str(parent.id)
    if overridden:
        await _dismiss(parent, "analysis_wrong")
    github = MagicMock()
    github.list_all_cached_repositories.return_value = [{"full_name": eligible, "private": True}]
    selector = "products.tasks.backend.logic.repo_selection.agent"
    activity = "products.signals.backend.temporal.agentic.select_repository"
    with (
        patch(f"{selector}.resolve_team_github_integration", return_value=github),
        patch(f"{selector}._list_candidate_repos", return_value=[eligible]),
        patch(f"{selector}._list_eligible_full_names", return_value={eligible}),
        patch(f"{selector}.GitHubRepositoryFullCache") as cache,
        patch(f"{selector}.MultiTurnSession.start", new_callable=AsyncMock) as start,
        patch(
            "products.signals.backend.report_generation.select_repo.resolve_agent_runtime", return_value=DEFAULT_RUNTIME
        ),
        patch(f"{activity}._resolve_sandbox_user_id", return_value=1),
        patch(f"{activity}.get_or_create_signals_sandbox_env", return_value=None),
        patch(f"{activity}.Heartbeater"),
    ):
        cache.return_value.sync_full_cache = AsyncMock()
        result = await select_repository_activity(
            SelectRepositoryInput(team_id=ateam.id, report_id=assigned.report_id, signals=[])
        )

    assert result.repository == expected
    if expected is None:
        assert "Choose a repository" in result.reason
    start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["already_fixed", "wrong_repo"])
async def test_latest_dismissal_decides_whether_a_suppressed_report_forks(ateam, reason):
    parent = await _suppressed_report(ateam, reason)
    await _dismiss(parent, "wontfix_intentional")

    result = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )

    assert result.report_id == str(parent.id)
    assert result.promoted is False


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["already_fixed", "wrong_repo", "other"])
@pytest.mark.parametrize("repeat_feedback", [False, True])
@pytest.mark.parametrize("restore_parent", [False, True])
async def test_second_recurrence_signal_joins_the_open_fork(ateam, reason, repeat_feedback, restore_parent):
    # A parent that absorbed hundreds of signals must produce one live recurrence report, not one
    # per signal: the second signal accumulates on the first signal's fork.
    parent = await _suppressed_report(ateam, reason)

    first = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD * 0.5)
    )
    if repeat_feedback:
        await _dismiss(parent, reason)
    if restore_parent:
        parent.status = SignalReport.Status.READY
        await database_sync_to_async(parent.save)(update_fields=["status"])
    second = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD * 0.5)
    )

    assert second.report_id == first.report_id
    fork = await database_sync_to_async(SignalReport.objects.get)(id=first.report_id)
    assert fork.signal_count == 2
    assert fork.total_weight == pytest.approx(WEIGHT_THRESHOLD)
    # The second signal carried the fork over the weight threshold, so it promoted on its own.
    assert second.promoted is True
    assert fork.status == SignalReport.Status.CANDIDATE
    forks = await database_sync_to_async(
        lambda: SignalReport.objects.filter(team=ateam).exclude(id=parent.id).count()
    )()
    assert forks == 1


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_recurrence_forks_again_once_the_previous_fork_is_resolved(ateam):
    # A fork that was itself resolved has made its own claim that the issue is gone, so the next
    # signal must not be absorbed into it either.
    parent = await _suppressed_report(ateam, "already_fixed")
    first = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )

    def _resolve() -> None:
        fork = SignalReport.objects.get(id=first.report_id)
        fork.status = SignalReport.Status.RESOLVED
        fork.save(update_fields=["status"])

    await database_sync_to_async(_resolve)()

    second = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )

    assert second.report_id not in (str(parent.id), first.report_id)
    third = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )
    assert third.report_id == second.report_id


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("dismissal_reason", [MERGE_DISMISSAL_REASON, "wontfix_intentional"])
async def test_signal_follows_a_merge_pointer_to_the_survivor(ateam, dismissal_reason):
    # A merged report keeps absorbing matches otherwise: its signals stay in the semantic index
    # under its own id until the re-emit lands, and a suppressed report accrues them silently.
    # Only a merge redirects. A hand-written `duplicate_of` on a report dismissed for any other
    # reason leaves it the sink it was.
    survivor = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam, status=SignalReport.Status.READY, title="survivor", summary="survivor summary"
    )
    source = await _suppressed_report(ateam, dismissal_reason)
    await database_sync_to_async(SignalReportArtefact.add_log)(
        team_id=ateam.id,
        report_id=str(source.id),
        content=ReportLink(kind=ReportLinkKind.DUPLICATE_OF, report_id=str(survivor.id)),
        attribution=ArtefactAttribution.system(),
    )

    result = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(source.id)), weight=WEIGHT_THRESHOLD)
    )

    assert result.report_id == str(survivor.id if dismissal_reason == MERGE_DISMISSAL_REASON else source.id)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("link_kind", [None, ReportLinkKind.FOLLOW_UP_OF])
async def test_generic_relation_does_not_redirect_recurrence(ateam, link_kind):
    parent = await _suppressed_report(ateam, "already_fixed")
    unrelated = await database_sync_to_async(SignalReport.objects.create)(team=ateam)
    await database_sync_to_async(SignalReportArtefact.add_log)(
        team_id=ateam.id,
        report_id=str(unrelated.id),
        content=(
            RelatedTo(report_id=str(parent.id))
            if link_kind is None
            else ReportLink(kind=link_kind, report_id=str(parent.id))
        ),
        attribution=ArtefactAttribution.system(),
    )

    result = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )

    assert result.report_id not in (str(parent.id), str(unrelated.id))


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["wontfix_intentional", "already_fixed"])
@pytest.mark.parametrize("restore_parent", [False, True])
async def test_suppressed_successor_controls_parent_matches(ateam, reason, restore_parent):
    parent = await _suppressed_report(ateam, "already_fixed")
    successor = await _suppressed_report(ateam, reason)
    await database_sync_to_async(SignalReportArtefact.add_log)(
        team_id=ateam.id,
        report_id=str(successor.id),
        content=ReportLink(kind=ReportLinkKind.RECURRENCE_OF, report_id=str(parent.id)),
        attribution=ArtefactAttribution.system(),
    )

    if restore_parent:
        parent.status = SignalReport.Status.READY
        await database_sync_to_async(parent.save)(update_fields=["status"])

    result = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=WEIGHT_THRESHOLD)
    )

    if reason == "wontfix_intentional":
        assert result.report_id == str(successor.id)
        assert result.promoted is False
    else:
        link = await database_sync_to_async(SignalReportArtefact.objects.get)(
            report_id=result.report_id, type=SignalReportArtefact.ArtefactType.REPORT_LINK
        )
        assert ReportLink.model_validate_json(link.content).report_id == str(successor.id)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("deleted_intermediate", [False, True])
@pytest.mark.parametrize("unsafe_successor", [False, True])
async def test_matching_uses_current_recurrence_before_specificity(ateam, deleted_intermediate, unsafe_successor):
    parent = await _suppressed_report(ateam, "already_fixed")
    intermediate = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.RESOLVED,
    )
    successor = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam, status=SignalReport.Status.POTENTIAL, title="Current recurrence"
    )
    if unsafe_successor:
        await database_sync_to_async(SignalReportArtefact.objects.create)(
            team=ateam,
            report=successor,
            type=SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT,
            content='{"choice": false}',
        )
    for child, ancestor in [(intermediate, parent), (successor, intermediate)]:
        await database_sync_to_async(SignalReportArtefact.add_log)(
            team_id=ateam.id,
            report_id=str(child.id),
            content=ReportLink(kind=ReportLinkKind.RECURRENCE_OF, report_id=str(ancestor.id)),
            attribution=ArtefactAttribution.system(),
        )
    if deleted_intermediate:
        intermediate.status = SignalReport.Status.DELETED
        await database_sync_to_async(intermediate.save)(update_fields=["status"])
    with patch(
        "products.signals.backend.temporal.grouping.match_signal_to_report",
        new=AsyncMock(return_value=_existing_match(str(parent.id))),
    ):
        match = await match_signal_to_report_activity(
            MatchSignalToReportInput(
                team_id=ateam.id,
                description="The problem returned",
                source_product="test",
                source_type="test",
                queries=[],
                query_results=[],
                report_contexts={},
            )
        )
    assert isinstance(match, ExistingReportMatch)
    assert match.report_id == str(successor.id)
    assert match.report_title == ("" if unsafe_successor else "Current recurrence")

    assigned = await assign_and_emit_signal_activity(
        _build_input(ateam.id, _existing_match(str(parent.id)), weight=0.1)
    )
    assert assigned.report_id == str(successor.id)
    await database_sync_to_async(intermediate.refresh_from_db)()
    assert intermediate.signal_count == 0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_source_sync_matches_without_semantic_rejudgment(ateam):
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam, status=SignalReport.Status.READY, title="Existing source report"
    )
    source_match = SourceSignalMatch(signal_id=str(uuid.uuid4()), report_id=str(report.id))
    with (
        patch(f"{GROUPING_MODULE_PATH}.fetch_source_signal_matches", return_value={"source-1": [source_match]}),
        patch(f"{GROUPING_MODULE_PATH}.match_signal_to_report", new=AsyncMock()) as semantic_match,
    ):
        match = await match_signal_to_report_activity(
            MatchSignalToReportInput(
                team_id=ateam.id,
                description="Updated source content",
                source_product="github",
                source_type="issue",
                source_id="source-1",
                sync_with_source=True,
                queries=[],
                query_results=[],
                report_contexts={},
            )
        )

    assert isinstance(match, ExistingReportMatch)
    assert match.report_id == str(report.id)
    assert match.match_metadata.parent_signal_id == source_match.signal_id
    assert match.source_synced is True
    semantic_match.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,other_team,attaches",
    [
        (SignalReport.Status.READY, False, True),
        (SignalReport.Status.PENDING_INPUT, False, True),
        (SignalReport.Status.RESOLVED, False, False),
        (SignalReport.Status.SUPPRESSED, False, False),
        (SignalReport.Status.FAILED, False, False),
        (SignalReport.Status.CLOSED, False, False),
        (SignalReport.Status.DELETED, False, False),
        (SignalReport.Status.READY, True, False),
    ],
)
async def test_github_issue_signal_attaches_to_the_open_report_naming_it_as_source_issue(
    ateam, status, other_team, attaches
):
    owner = (
        await database_sync_to_async(Team.objects.create)(organization=ateam.organization, name="Other project")
        if other_team
        else ateam
    )
    triggering_signal_id = uuid.uuid4()
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=owner, status=status, title="Scout report", triggering_signal_id=triggering_signal_id
    )
    await database_sync_to_async(SignalReportArtefact.add_log)(
        team_id=owner.id,
        report_id=str(report.id),
        content=SourceIssue.github("acme/widgets", 42),
        attribution=ArtefactAttribution.system(),
    )
    semantic = NewReportMatch(
        title="Exports time out", summary="", match_metadata=NoMatchMetadata(reason="nothing similar")
    )
    with (
        patch(f"{GROUPING_MODULE_PATH}.fetch_source_signal_matches", return_value={}),
        patch(f"{GROUPING_MODULE_PATH}.match_signal_to_report", new=AsyncMock(return_value=semantic)) as semantic_match,
    ):
        match = await match_signal_to_report_activity(
            MatchSignalToReportInput(
                team_id=ateam.id,
                description="Exports time out on large date ranges",
                source_product="github",
                source_type="issue",
                source_id="2001",
                sync_with_source=True,
                queries=[],
                query_results=[],
                report_contexts={},
                source_issue_url="https://github.com/Acme/Widgets/issues/42",
            )
        )

    if attaches:
        assert isinstance(match, ExistingReportMatch)
        assert match.report_id == str(report.id)
        assert match.match_metadata.parent_signal_id == str(triggering_signal_id)
        assert match.source_issue_matched is True
        semantic_match.assert_not_awaited()
    else:
        assert match is semantic


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "joins_existing,source_product,source_type,recorded",
    [
        (False, "github", "issue", True),
        (True, "github", "issue", True),
        (False, "conversations", "ticket", False),
    ],
)
async def test_github_issue_signal_records_its_issue_on_the_report_it_lands_on(
    ateam, joins_existing, source_product, source_type, recorded
):
    url = "https://github.com/Acme/Widgets/issues/42"
    if joins_existing:
        existing = await database_sync_to_async(SignalReport.objects.create)(
            team=ateam, status=SignalReport.Status.POTENTIAL, title="Exports time out"
        )
        match: ExistingReportMatch | NewReportMatch = _existing_match(str(existing.id))
    else:
        match = _new_match()
    input_ = replace(
        _build_input(ateam.id, match, weight=WEIGHT_THRESHOLD * 0.5, source_product=source_product),
        source_type=source_type,
        extra={"html_url": url, "number": 42, "state": "open", "locked": False},
    )

    result = await assign_and_emit_signal_activity(input_)

    held = await database_sync_to_async(source_issues_by_report)(team_id=ateam.id, report_ids=[result.report_id])
    found = await database_sync_to_async(open_report_for_source_issue)(team_id=ateam.id, url=url)
    if recorded:
        assert held == {result.report_id: [SourceIssue.github("acme/widgets", 42)]}
        assert found is not None and str(found.id) == result.report_id
    else:
        assert held == {}
        assert found is None


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("researching,pending_is_driver", [(False, False), (True, False), (True, True)])
async def test_source_refresh_bypasses_research_buckets_and_emits_telemetry(
    ateam, patch_side_effects, researching, pending_is_driver
):
    pending_signal_id = uuid.uuid4() if researching else None
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.IN_PROGRESS if researching else SignalReport.Status.READY,
        total_weight=2,
        signal_count=2,
        signals_researched=2,
        triggering_signal_id=pending_signal_id if pending_is_driver else uuid.uuid4(),
        pending_triggering_signal_id=pending_signal_id,
    )
    if pending_signal_id is not None:
        await database_sync_to_async(record_llm_spend)(
            team_id=ateam.id, signal_id=str(pending_signal_id), stage="grouping", token_cost_microusd=100
        )
        await database_sync_to_async(complete_signal_pipeline)(
            team_id=ateam.id, signal_id=str(pending_signal_id), report_id=str(report.id)
        )
        pending_spend = await database_sync_to_async(
            lambda: SignalSpend.objects.for_team(ateam.id).get(signal_id=pending_signal_id)
        )()
        assert pending_spend.finalized_at is None
    input_ = _build_input(ateam.id, _existing_match(str(report.id), source_synced=True), weight=0.5)
    input_.sync_with_source = True

    result = await assign_and_emit_signal_activity(input_)

    assert result.report_id == str(report.id)
    assert result.promoted is not researching
    await database_sync_to_async(report.refresh_from_db)()
    assert report.status == (SignalReport.Status.IN_PROGRESS if researching else SignalReport.Status.CANDIDATE)
    if researching:
        assert str(report.pending_triggering_signal_id) == input_.signal_id
        await database_sync_to_async(pending_spend.refresh_from_db)()
        assert (pending_spend.finalized_at is None) is pending_is_driver
        assert pending_spend.spend > 0
        await database_sync_to_async(complete_signal_pipeline)(
            team_id=ateam.id, signal_id=str(pending_signal_id), report_id=str(report.id)
        )
        await database_sync_to_async(pending_spend.refresh_from_db)()
        assert (pending_spend.finalized_at is None) is pending_is_driver
    events = [call.kwargs["event"] for call in patch_side_effects["capture"].call_args_list]
    assert "signal_source_report_refresh_requested" in events
    refresh = next(
        call.kwargs["properties"]
        for call in patch_side_effects["capture"].call_args_list
        if call.kwargs["event"] == "signal_source_report_refresh_requested"
    )
    assert refresh["report_id"] == str(report.id)
    assert refresh["created_recurrence"] is False
    association = await SignalEmissionRecord.objects.aget(
        team_id=ateam.id,
        source_product=input_.source_product,
        source_type=input_.source_type,
        source_id=input_.source_id,
    )
    assert association.signal_id == input_.signal_id
    assert association.report_id == str(report.id)


@pytest.mark.parametrize(
    ("signals_researched", "expected"),
    [
        (0, 1),
        (1, 2),
        (2, 4),
        (4, 10),
        # Past the last bucket: the report never researches again however many signals arrive.
        (10, None),
        (40, None),
        # First pass ran late (the weight threshold held the report back), so buckets 2 and 4 are
        # already behind it — the next pass waits for 10 rather than firing twice back to back.
        (5, 10),
    ],
)
def test_next_research_bucket(signals_researched: int, expected: int | None):
    assert next_research_bucket(signals_researched) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("signals_researched", "run_count", "starting_signal_count", "expected_promoted"),
    [
        # The signal that reaches a bucket promotes; the ones below it do not. Walking the default
        # 1,2,4,10 buckets end to end is what would catch a regression to the old
        # re-research-on-every-signal behavior.
        (1, 1, 1, True),
        (2, 2, 2, False),
        (2, 2, 3, True),
        (4, 3, 4, False),
        (4, 3, 6, False),
        (4, 3, 8, False),
        (4, 3, 9, True),
        # Researched at the last bucket: nothing re-promotes, however many signals arrive.
        (10, 4, 10, False),
        (10, 4, 40, False),
        # A report already past a bucket when its pass completed skips that bucket rather than
        # firing on top of the pass that just covered it.
        (5, 2, 5, False),
        (5, 2, 9, True),
        # Attempts are not passes: runs that burned run_count without reaching READY (the summary
        # workflow's quota gates revert to CANDIDATE and keep the counter) must not cap the report.
        (1, 9, 1, True),
    ],
)
async def test_ready_report_re_promotes_only_on_a_bucket(
    ateam, signals_researched: int, run_count: int, starting_signal_count: int, expected_promoted: bool
):
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=2.0,
        signal_count=starting_signal_count,
        run_count=run_count,
        signals_researched=signals_researched,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is expected_promoted
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    expected_status = SignalReport.Status.CANDIDATE if expected_promoted else SignalReport.Status.READY
    assert refreshed.status == expected_status


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("signals_at_run", "starting_signal_count", "expected_promoted"),
    [
        # Researched before the column existed: the count the last run started on is read back from
        # its signals_at_run stamp. Reading the null column as 0 would put the whole READY backlog
        # at bucket 1 and re-research it on its next signal.
        (13, 12, False),
        (10, 8, False),
        (10, 9, True),
        (4, 1, True),
        # Created READY outside the summary workflow, with no run stamp at all.
        (0, 0, True),
    ],
)
async def test_ready_report_without_a_recorded_pass_reads_the_run_stamp(
    ateam, signals_at_run: int, starting_signal_count: int, expected_promoted: bool
):
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=2.0,
        signal_count=starting_signal_count,
        signals_at_run=signals_at_run,
        run_count=1,
        signals_researched=None,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is expected_promoted


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_signal_between_buckets_is_still_assigned(ateam, patch_side_effects):
    """Withholding research must not withhold the signal: it is still counted, weighted, and emitted
    to ClickHouse (not marked deleted), so the next bucket can be reached."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=2.0,
        signal_count=4,
        run_count=3,
        signals_researched=4,
        title="original title",
        summary="original summary",
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is False
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.promoted_at is None
    assert refreshed.signal_count == 5
    assert refreshed.total_weight == pytest.approx(2.5)
    emit_kwargs = patch_side_effects["emit"].call_args.kwargs
    assert emit_kwargs["metadata"].get("deleted") is not True
    assert emit_kwargs["models"] == ["text-embedding-3-small-1536", "text-embedding-3-large-3072"]


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("signals_researched", "starting_signal_count", "expected_reason", "expected_next_bucket"),
    [
        (4, 4, "below_next_bucket", 10),
        (10, 10, "buckets_exhausted", None),
    ],
)
async def test_withheld_research_emits_skipped_event(
    ateam,
    patch_side_effects,
    signals_researched: int,
    starting_signal_count: int,
    expected_reason: str,
    expected_next_bucket: int | None,
):
    """signal_report_reresearch_skipped is how the withheld research volume is measured, and
    skip_reason is what separates a report waiting for its next bucket from one that is done."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=2.0,
        signal_count=starting_signal_count,
        run_count=3,
        signals_researched=signals_researched,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is False
    events = [call.kwargs["event"] for call in patch_side_effects["capture"].call_args_list]
    assert events == ["signal_assigned_to_report", "signal_report_reresearch_skipped"]
    skipped = next(
        c.kwargs["properties"]
        for c in patch_side_effects["capture"].call_args_list
        if c.kwargs["event"] == "signal_report_reresearch_skipped"
    )
    assert skipped["report_id"] == str(report.id)
    assert skipped["signal_count"] == starting_signal_count + 1
    assert skipped["status"] == SignalReport.Status.READY
    assert skipped["run_count"] == 3
    assert skipped["signals_researched"] == signals_researched
    assert skipped["skip_reason"] == expected_reason
    assert skipped["next_bucket"] == expected_next_bucket
    assert skipped["source_id"] == input_.source_id


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_promotion_on_a_bucket_does_not_emit_skipped_event(ateam, patch_side_effects):
    """A report that reaches its next bucket re-promotes normally and fires only the assign event."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.READY,
        total_weight=1.5,
        signal_count=1,
        run_count=1,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    await assign_and_emit_signal_activity(input_)

    # The model-level signal_report_status_changed label (READY -> CANDIDATE re-promotion) rides
    # the same analytics client; this test asserts the pipeline's own telemetry only.
    events = [
        call.kwargs["event"]
        for call in patch_side_effects["capture"].call_args_list
        if call.kwargs["event"] != "signal_report_status_changed"
    ]
    assert events == ["signal_assigned_to_report"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_potential_promotes_past_last_bucket_for_first_research(ateam):
    """Buckets only gate re-research. A POTENTIAL report that grew past the last bucket without ever
    being researched still promotes for its first pass."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.POTENTIAL,
        total_weight=WEIGHT_THRESHOLD,
        signal_count=15,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is True
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.CANDIDATE


# ---------------------------------------------------------------------------
# States that should NOT promote
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "starting_status",
    [
        SignalReport.Status.IN_PROGRESS,
        SignalReport.Status.PENDING_INPUT,
        SignalReport.Status.SUPPRESSED,
    ],
)
async def test_non_promoting_states_increment_counters_but_do_not_promote(ateam, starting_status):
    """For IN_PROGRESS / PENDING_INPUT / SUPPRESSED:
    - weight + signal_count still update
    - status is unchanged
    - promoted=False so no workflow spawn attempt
    """
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=starting_status,
        total_weight=1.0,
        signal_count=2,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    result = await assign_and_emit_signal_activity(input_)

    assert result.promoted is False
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == starting_status
    assert refreshed.total_weight == pytest.approx(1.5)
    assert refreshed.signal_count == 3


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "signals_at_run", "signals_researched", "unsafe", "expected_title"),
    [
        (SignalReport.Status.POTENTIAL, 0, None, False, "specificity title"),
        # A first run stamps signals_at_run when it starts, before its research completes.
        (SignalReport.Status.IN_PROGRESS, 7, None, False, "specificity title"),
        (SignalReport.Status.READY, 7, 4, False, "researched title"),
        (SignalReport.Status.READY, 7, 4, True, "researched title"),
    ],
)
async def test_specificity_title_only_renames_unresearched_reports(
    ateam, status, signals_at_run, signals_researched, unsafe, expected_title
):
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=status,
        total_weight=0.5,
        signal_count=4,
        signals_at_run=signals_at_run,
        signals_researched=signals_researched,
        title="researched title",
        summary="researched summary",
    )
    if unsafe:
        await database_sync_to_async(SignalReportArtefact.objects.create)(
            team=ateam,
            report=report,
            type=SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT,
            content='{"choice": false}',
        )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)))
    input_.updated_title = "specificity title"

    result = await assign_and_emit_signal_activity(input_)

    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.title == expected_title
    assert result.report_title == ("" if unsafe else expected_title)
    assert refreshed.signal_count == 5


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "signals_at_run", "signals_researched", "expect_summary_in_prompt"),
    [
        (SignalReport.Status.POTENTIAL, 0, None, False),
        # A first run stamps signals_at_run when it starts, before its research completes.
        (SignalReport.Status.IN_PROGRESS, 7, None, False),
        (SignalReport.Status.READY, 7, 4, True),
        # Researched before signals_researched existed: only the READY run stamp proves the pass.
        (SignalReport.Status.READY, 7, None, True),
    ],
)
async def test_specificity_gate_judges_against_the_researched_cause(
    ateam, status, signals_at_run, signals_researched, expect_summary_in_prompt
):
    report_title = "Handle failed source config loads"
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=status,
        total_weight=0.5,
        signal_count=4,
        signals_at_run=signals_at_run,
        signals_researched=signals_researched,
        title=report_title,
        summary="The settings page crashes when the source config request fails.",
    )
    call_llm = AsyncMock(return_value=SpecificityResult(pr_title="t", specific_enough=False, reason="r"))

    with patch(f"{GROUPING_MODULE_PATH}.call_llm", call_llm):
        await verify_match_specificity_activity(
            VerifyMatchSpecificityInput(
                team_id=ateam.id,
                report_id=str(report.id),
                report_title=report_title,
                new_signal_description="Saving an autonomy setting returns a 500",
                new_signal_source_product="session_replay",
                new_signal_source_type="observation",
                group_signals=[],
            )
        )

    user_prompt = call_llm.call_args.kwargs["user_prompt"]
    assert ("The settings page crashes when the source config request fails." in user_prompt) is (
        expect_summary_in_prompt
    )


# ---------------------------------------------------------------------------
# DELETED report short-circuit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_deleted_report_skips_counter_updates_and_marks_signal_deleted(ateam, patch_side_effects):
    """When a signal matches a DELETED report:
    - counters are NOT incremented
    - status remains DELETED
    - the signal is still emitted to ClickHouse but marked deleted=True in metadata
    - soft_delete_report_signals is invoked to clean up stale rows
    """
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.DELETED,
        total_weight=2.0,
        signal_count=3,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    await database_sync_to_async(record_llm_spend)(
        token_cost_microusd=123_456,
        team_id=ateam.id,
        signal_id=input_.signal_id,
        stage="actionability",
    )
    result = await assign_and_emit_signal_activity(input_)
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["total_spend"] == 12.3456
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["spend_accounting_failed_stages"] == []
    patch_side_effects["temporal"].start_workflow.assert_not_called()

    assert result.promoted is False
    refreshed = await database_sync_to_async(SignalReport.objects.get)(id=report.id)
    assert refreshed.status == SignalReport.Status.DELETED
    assert refreshed.total_weight == 2.0
    assert refreshed.signal_count == 3

    patch_side_effects["soft_delete"].assert_called_once()
    emit_kwargs = patch_side_effects["emit"].call_args.kwargs
    assert emit_kwargs["metadata"]["deleted"] is True
    assert emit_kwargs["models"] == ["text-embedding-3-small-1536", "text-embedding-3-large-3072"]


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_deleted_report_emits_matched_deleted_telemetry(ateam, patch_side_effects):
    """A signal that dedupes into a DELETED report fires signal_matched_deleted_report (so the
    emit->assign funnel stays complete) and never signal_assigned_to_report."""
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.DELETED,
        total_weight=2.0,
        signal_count=3,
    )
    input_ = _build_input(ateam.id, _existing_match(str(report.id)), weight=0.5)

    await assign_and_emit_signal_activity(input_)

    events = [call.kwargs["event"] for call in patch_side_effects["capture"].call_args_list]
    assert events == ["signal_matched_deleted_report"]
    properties = patch_side_effects["capture"].call_args.kwargs["properties"]
    assert properties["report_id"] == str(report.id)
    assert properties["source_id"] == input_.source_id
    assert properties["source_product"] == "conversations"


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["trial_source", "free_system_source", "unfunded_source"])
async def test_grouping_leaves_trial_admission_to_report_pass(ateam, kind):
    from products.signals.backend.spend import record_llm_spend
    from products.signals.backend.trial.policy import TrialPolicy, TrialRefused
    from products.signals.backend.trial.reports import prepare_report_pass

    inputs = _build_input(ateam.id, _new_match(), weight=WEIGHT_THRESHOLD)
    if kind == "free_system_source":
        inputs.source_product = SignalSourceProduct.HEALTH_CHECKS

    def exhaust():
        grant = TrialPolicy(ateam).claim(user_id=42)
        record_llm_spend(
            "accepted-signal",
            team_id=ateam.id,
            signal_id=inputs.signal_id if kind == "trial_source" else str(uuid.uuid4()),
            stage="grouping",
            token_cost_microusd=grant.allowance_microusd + 1,
            trial_grant_id=str(grant.id),
        )

    with (
        patch("products.signals.backend.trial.policy.posthoganalytics.feature_enabled", return_value=True),
        patch("products.signals.backend.trial.billing.paid_trial_continuation_authorized", return_value=False),
    ):
        await database_sync_to_async(exhaust)()
        result = await assign_and_emit_signal_activity(inputs)
        assert result.promoted is True
        if kind == "unfunded_source":
            with pytest.raises(TrialRefused):
                await database_sync_to_async(prepare_report_pass)(
                    team=ateam, report_id=result.report_id, operation_key="first", signal_id=inputs.signal_id
                )
        else:
            await database_sync_to_async(prepare_report_pass)(
                team=ateam, report_id=result.report_id, operation_key="first", signal_id=inputs.signal_id
            )


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_grouping_does_not_recheck_limits(ateam, patch_side_effects):
    with (
        patch("products.signals.backend.quota.is_team_signals_quota_limited", return_value=True) as billing,
        patch(
            "products.signals.backend.daily_limit.daily_report_limit_gate",
            return_value=DailyReportLimitGate(limited=True, limit=2, reports_today=2),
        ) as daily,
    ):
        result = await assign_and_emit_signal_activity(_build_input(ateam.id, _new_match(), weight=WEIGHT_THRESHOLD))

    billing.assert_not_called()
    daily.assert_not_called()
    assert result.promoted is True
    report = await database_sync_to_async(SignalReport.objects.get)(id=result.report_id)
    assert report.status == SignalReport.Status.CANDIDATE
    assert report.signal_count == 1
    assert report.total_weight == pytest.approx(WEIGHT_THRESHOLD)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "source_product,exempt", [("health_checks", True), ("engineering_analytics", True), ("error_tracking", False)]
)
async def test_signal_crossing_next_bucket_owns_next_research_pass(ateam, source_product, exempt):
    original_driver = uuid.uuid4()
    report = await database_sync_to_async(SignalReport.objects.create)(
        team=ateam,
        status=SignalReport.Status.CANDIDATE,
        signal_count=2,
        total_weight=2,
        triggering_signal_id=original_driver,
    )
    await mark_report_in_progress_activity(
        MarkReportInProgressInput(team_id=ateam.id, report_id=str(report.id), signal_id=str(original_driver))
    )
    for _ in range(3):
        signal = _build_input(ateam.id, _existing_match(str(report.id)), source_product=source_product)
        await database_sync_to_async(record_llm_spend)(
            team_id=ateam.id, signal_id=signal.signal_id, stage="grouping", token_cost_microusd=100
        )
        await assign_and_emit_signal_activity(signal)
        await database_sync_to_async(report.refresh_from_db)()
        assert report.triggering_signal_id == original_driver
        if report.signal_count == 3:
            assert report.pending_triggering_signal_id is None
        elif report.signal_count == 4:
            next_driver = signal.signal_id
            assert str(report.pending_triggering_signal_id) == next_driver
        else:
            assert str(report.pending_triggering_signal_id) == next_driver

    await database_sync_to_async(finish_report_spend)(
        team_id=ateam.id, report_id=str(report.id), signal_id=str(original_driver)
    )
    pending = await database_sync_to_async(lambda: SignalSpend.objects.for_team(ateam.id).get(signal_id=next_driver))()
    finalized_at = pending.finalized_at
    assert finalized_at is not None
    assert pending.billing_exempt is exempt
    await database_sync_to_async(complete_signal_pipeline)(
        team_id=ateam.id, report_id=str(report.id), signal_id=next_driver, billing_exempt=exempt
    )
    await database_sync_to_async(pending.refresh_from_db)()
    assert pending.finalized_at == finalized_at
    assert pending.billing_exempt is exempt


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_replay_preserves_deleted_report_metadata(ateam, patch_side_effects):
    report = await SignalReport.objects.acreate(team=ateam, status=SignalReport.Status.READY)
    signal = _build_input(ateam.id, _existing_match(str(report.id)))
    await assign_and_emit_signal_activity(signal)
    report.status = SignalReport.Status.DELETED
    await database_sync_to_async(report.save)(update_fields=["status"])

    await assign_and_emit_signal_activity(signal)

    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["deleted"] is True


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_replay_follows_merge_and_recovers_candidate(ateam, patch_side_effects):
    source = await SignalReport.objects.acreate(team=ateam, status=SignalReport.Status.READY)
    signal = _build_input(ateam.id, _existing_match(str(source.id)))
    await assign_and_emit_signal_activity(signal)
    survivor = await SignalReport.objects.acreate(
        team=ateam, status=SignalReport.Status.CANDIDATE, triggering_signal_id=uuid.uuid4()
    )
    source.status = SignalReport.Status.SUPPRESSED
    await database_sync_to_async(source.save)(update_fields=["status"])
    await database_sync_to_async(SignalReportArtefact.append_dismissal)(
        team_id=ateam.id,
        report_id=str(source.id),
        content=Dismissal(reason=MERGE_DISMISSAL_REASON),
        attribution=ArtefactAttribution.system(),
    )
    await database_sync_to_async(SignalReportArtefact.add_log)(
        team_id=ateam.id,
        report_id=str(source.id),
        content=ReportLink(kind=ReportLinkKind.DUPLICATE_OF, report_id=str(survivor.id)),
        attribution=ArtefactAttribution.system(),
    )

    result = await assign_and_emit_signal_activity(signal)

    assert result.report_id == str(survivor.id)
    assert result.promoted is True
    assert result.triggering_signal_id == str(survivor.triggering_signal_id)
    assert patch_side_effects["emit"].call_args.kwargs["metadata"]["report_id"] == str(survivor.id)
