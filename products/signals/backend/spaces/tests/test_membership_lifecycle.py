from contextlib import nullcontext
from typing import Any
from uuid import UUID, uuid4

import pytest
from unittest.mock import AsyncMock, patch

from django.db import connection

from asgiref.sync import async_to_sync

from posthog.models import Team
from posthog.models.file_system.file_system import FileSystem
from posthog.models.scoping import team_scope

from products.signals.backend.models import (
    ArtefactAttribution,
    SignalReport,
    SignalScoutConfig,
    SignalScoutRun,
    SignalSourceConfig,
)
from products.signals.backend.report_merge import merge_reports
from products.signals.backend.scout_harness.tools.report import EmitReportResult, ReportEvidence, emit_report_sync
from products.signals.backend.scout_harness.tools.report_author import ScoutRunReportAuthor
from products.signals.backend.spaces.membership import _lock_key_share, add_reports, file_scout_report
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceReport
from products.signals.backend.temporal.grouping import AssignAndEmitSignalInput, assign_and_emit_signal_activity
from products.signals.backend.temporal.report_safety_judge import SafetyJudgeResponse
from products.signals.backend.temporal.types import ExistingReportMatch, MatchedMetadata
from products.signals.backend.test.test_scout_harness_api import _make_run


def _space(team: Team, name: str) -> SignalSpace:
    folder = FileSystem.objects.create(team=team, type="folder", path=name, depth=1)
    return SignalSpace.objects.for_team(team.id).create(team=team, collection=folder)


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["emit", "replay", "deleted_folder", "unattached", "space_deleted_after_read"])
def test_scout_report_membership(team: Team, case: str) -> None:
    space = _space(team, "Checkout")
    team.organization.is_ai_data_processing_approved = True
    team.organization.save(update_fields=["is_ai_data_processing_approved"])
    SignalSourceConfig.objects.update_or_create(
        team=team, source_product="signals_scout", source_type="cross_source_issue", defaults={"enabled": True}
    )
    with team_scope(team.id):
        run = _make_run(team)
    assert run.scout_config_id is not None
    config = SignalScoutConfig.objects.for_team(team.id).filter(id=run.scout_config_id)
    if case != "unattached":
        config.update(space=space)
    if case == "deleted_folder":
        folders = FileSystem.objects.filter(pk=space.collection_id)
        folders._raw_delete(folders.db)

    def emit() -> EmitReportResult:
        return emit_report_sync(
            team=team,
            author=ScoutRunReportAuthor(run=run),
            title="Checkout retries",
            summary="The checkout form submitted twice.",
            evidence=[ReportEvidence(source_id="checkout-retry", description="Duplicate submit")],
            actionability="immediately_actionable",
            actionability_explanation="Disable the button after submission.",
            idempotency_key="checkout-retry",
        )

    def delete_the_space_first(space: SignalSpace, **kwargs: Any) -> None:
        SignalSpace.all_teams.filter(pk=space.pk).delete()
        add_reports(space, **kwargs)

    with (
        patch("products.signals.backend.spaces.membership.add_reports", side_effect=delete_the_space_first)
        if case == "space_deleted_after_read"
        else nullcontext(),
        team_scope(team.id),
        patch(
            "products.signals.backend.scout_report.judge.judge_report_safety",
            new=AsyncMock(return_value=SafetyJudgeResponse(choice=True, explanation="")),
        ),
        patch("products.signals.backend.scout_report.persistence.emit_embedding_request"),
        patch("products.signals.backend.scout_harness.tools.report.capture_internal"),
        patch("products.signals.backend.auto_start.maybe_autostart_from_report_artefacts", new=AsyncMock()),
    ):
        result = emit()
        assert result.emitted and result.report_id is not None
        if case == "replay":
            config.update(space=_space(team, "Payments"))
            replay = emit()
            assert replay.idempotent_replay and replay.report_id == result.report_id

    links = SignalSpaceReport.objects.for_team(team.id).filter(report_id=result.report_id)
    assert list(links.values_list("space_id", "source")) == (
        []
        if case in ("deleted_folder", "unattached", "space_deleted_after_read")
        else [(space.id, SignalSpaceReport.Source.SCOUT)]
    )


@pytest.mark.django_db
def test_merge_keeps_existing_membership_and_adds_spaces_from_all_sources(team: Team) -> None:
    child = Team.objects.create(organization_id=team.organization_id, parent_team=team, name="Staging")
    survivor, first, second = [
        SignalReport.objects.create(team=child, status=SignalReport.Status.READY) for _ in range(3)
    ]
    shared, original, first_only, second_only, archived = [
        _space(team, name) for name in ("Shared", "Checkout", "Search", "Billing", "Archive")
    ]
    links = SignalSpaceReport.objects.for_team(team.id)
    for report, space in (
        (survivor, original),
        (survivor, shared),
        (first, shared),
        (first, first_only),
        (second, second_only),
        (second, archived),
    ):
        links.create(team=team, report=report, space=space, source=SignalSpaceReport.Source.PERSON)
    FileSystem.objects.filter(pk=archived.collection_id).update(path="Old/Archive", depth=2)

    merge_reports(
        team=child,
        survivor=survivor,
        source_ids=[str(first.id), str(second.id)],
        attribution=ArtefactAttribution.system(),
    )

    assert set(links.filter(report=survivor).values_list("space_id", "source")) == {
        (original.id, SignalSpaceReport.Source.PERSON),
        (shared.id, SignalSpaceReport.Source.PERSON),
        (first_only.id, SignalSpaceReport.Source.MERGE),
        (second_only.id, SignalSpaceReport.Source.MERGE),
    }


@pytest.mark.django_db
def test_a_run_without_a_scout_config_files_nothing(team: Team) -> None:
    space = _space(team, "Checkout")
    with team_scope(team.id):
        run = _make_run(team)
    SignalScoutRun.all_teams.filter(pk=run.pk).update(scout_config=None)
    run.refresh_from_db()
    report = SignalReport.objects.create(team=team, status=SignalReport.Status.READY)

    file_scout_report(run, report.id)

    assert not space.scouts.exists()
    assert not SignalSpaceReport.objects.for_team(team.id).exists()


@pytest.mark.django_db
def test_merge_copies_nothing_from_a_space_deleted_after_the_read(team: Team) -> None:
    survivor, source = [SignalReport.objects.create(team=team, status=SignalReport.Status.READY) for _ in range(2)]
    space = _space(team, "Checkout")
    links = SignalSpaceReport.objects.for_team(team.id)
    links.create(team=team, report=source, space=space, source=SignalSpaceReport.Source.PERSON)

    def delete_the_space_first(model: type, ids: Any) -> set[UUID]:
        SignalSpace.all_teams.filter(pk=space.pk).delete()
        return _lock_key_share(model, ids)

    with patch("products.signals.backend.spaces.membership._lock_key_share", side_effect=delete_the_space_first):
        merge_reports(
            team=team, survivor=survivor, source_ids=[str(source.id)], attribution=ArtefactAttribution.system()
        )

    connection.check_constraints()
    assert not links.filter(report=survivor).exists()


@pytest.mark.django_db(transaction=True)
def test_recurrence_copies_the_resolved_reports_spaces(team: Team) -> None:
    parent = SignalReport.objects.create(team=team, status=SignalReport.Status.RESOLVED)
    spaces = [_space(team, name) for name in ("Search", "Billing")]
    links = SignalSpaceReport.objects.for_team(team.id)
    for space in spaces:
        links.create(team=team, report=parent, space=space, source=SignalSpaceReport.Source.AGENT)

    signal = AssignAndEmitSignalInput(
        team_id=team.id,
        signal_id=str(uuid4()),
        source_product="conversations",
        source_type="ticket",
        source_id="missing-result",
        description="A search result is missing again.",
        weight=0.1,
        extra={},
        embedding=[],
        match_result=ExistingReportMatch(
            report_id=str(parent.id),
            match_metadata=MatchedMetadata(
                parent_signal_id=str(uuid4()), match_query="missing result", reason="Same symptom"
            ),
        ),
    )
    with patch("products.signals.backend.temporal.grouping.emit_embedding_request"):
        fork = async_to_sync(assign_and_emit_signal_activity)(signal)

    assert UUID(fork.report_id) != parent.id
    assert set(links.filter(report_id=fork.report_id).values_list("space_id", "source")) == {
        (space.id, SignalSpaceReport.Source.MERGE) for space in spaces
    }
    assert set(links.filter(report=parent).values_list("space_id", "source")) == {
        (space.id, SignalSpaceReport.Source.AGENT) for space in spaces
    }
