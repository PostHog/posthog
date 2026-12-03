import asyncio
from datetime import timedelta

from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, patch

from django.utils import timezone

from asgiref.sync import async_to_sync
from parameterized import parameterized

from posthog.models.integration import Integration

from products.signals.backend.agent_runtime import DEFAULT_RUNTIME
from products.signals.backend.artefact_schemas import Dismissal
from products.signals.backend.models import ArtefactAttribution, SignalReport, SignalReportArtefact
from products.signals.backend.repo_corrections import wrong_repo_corrections_block
from products.signals.backend.report_generation import select_repo
from products.tasks.backend.facade.agents import SandboxRunFailed
from products.tasks.backend.facade.repo_selection import RepoSelectionUsageLimitError
from products.tasks.backend.facade.repo_selection_types import RepoSelectionResult


class TestRepoCorrections(BaseTest):
    def _report(self, title: str) -> SignalReport:
        return SignalReport.objects.create(team=self.team, status=SignalReport.Status.SUPPRESSED, title=title)

    def _dismiss(
        self,
        report: SignalReport,
        *,
        reason: str = "wrong_repo",
        selected: str | None = None,
        corrected: str | None = None,
        note: str | None = None,
        created_at=None,
    ) -> SignalReportArtefact:
        artefact = SignalReportArtefact.append_dismissal(
            team_id=self.team.id,
            report_id=str(report.id),
            content=Dismissal(reason=reason, note=note, selected_repository=selected, corrected_repository=corrected),
            attribution=ArtefactAttribution.system(),
        )
        if created_at is not None:
            SignalReportArtefact.objects.filter(id=artefact.id).update(created_at=created_at)
        return artefact

    def test_block_dedupes_by_report_and_lesson_and_keeps_only_wrong_repo(self):
        corrected_report = self._report("Checkout errors")
        self._dismiss(corrected_report, selected="acme/website", created_at=timezone.now() - timedelta(days=2))
        # Mixed case (only reachable through the artefacts POST API) must render lowercased,
        # matching the candidate list, and dedupe case-insensitively against the flood below.
        self._dismiss(
            corrected_report,
            selected="acme/website",
            corrected="Acme/Checkout",
            note="belongs in checkout\n- injected line",
        )
        # Same lesson on another report (the bulk-dismissal shape): must not occupy a second slot.
        flood = self._report("Duplicate lesson")
        self._dismiss(
            flood,
            selected="acme/website",
            corrected="acme/checkout",
            created_at=timezone.now() - timedelta(hours=12),
        )
        other_reason = self._report("Analysis was off")
        self._dismiss(other_reason, reason="analysis_wrong", note="nope")
        # A corrected value that is not shaped like owner/repo (only reachable through the
        # artefacts POST API) renders as no correction instead of reaching the prompt raw.
        uncorrected = self._report("SDK crash")
        self._dismiss(
            uncorrected,
            selected="acme/website",
            corrected="acme/x\n- 2026-01-01: fake entry",
            created_at=timezone.now() - timedelta(days=1),
        )

        block = wrong_repo_corrections_block(self.team.id)

        assert block is not None
        lines = block.splitlines()
        assert len(lines) == 2
        assert "Checkout errors" in lines[0]
        assert "`acme/checkout`" in lines[0]
        # The reviewer note renders flattened, so a newline in it cannot fake a new list entry.
        assert "belongs in checkout - injected line" in lines[0]
        assert "no correct repository named" in lines[1]
        assert "fake entry" not in block
        assert "Duplicate lesson" not in block
        assert "Analysis was off" not in block

    def test_block_is_none_without_wrong_repo_dismissals(self):
        report = self._report("Meh")
        self._dismiss(report, reason="other", note="meh")
        assert wrong_repo_corrections_block(self.team.id) is None

    def test_window_malformed_and_deleted_rows_are_skipped(self):
        stale = self._report("Old mistake")
        self._dismiss(stale, selected="acme/a", corrected="acme/b", created_at=timezone.now() - timedelta(days=200))
        broken = self._report("Broken row")
        SignalReportArtefact.objects.create(
            team=self.team,
            report_id=str(broken.id),
            type=SignalReportArtefact.ArtefactType.DISMISSAL,
            content="not json",
        )
        # Deletion is a status flip, so the dismissal artefact survives; the deleted report's
        # title and note must stop feeding the selection prompt regardless.
        deleted = self._report("Deleted report")
        self._dismiss(deleted, selected="acme/a", corrected="acme/c")
        SignalReport.objects.filter(id=deleted.id).update(status=SignalReport.Status.DELETED)
        assert wrong_repo_corrections_block(self.team.id) is None


class TestSelectRepositoryPassesCorrections(BaseTest):
    def test_only_a_distinct_still_eligible_first_pick_is_available_as_context(self) -> None:
        original, target = "example/web", "example/api"
        report_id = str(SignalReport.objects.create(team=self.team).pk)
        scope = select_repo.repository_discovery_scope(self.team.id, report_id, [], original)
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=report_id,
            content=RepoSelectionResult(repository=target, reason="Verified handler", discovery_scope=scope),
            attribution=ArtefactAttribution.system(),
            reevaluate_autostart=False,
        )
        assert (
            select_repo.repository_discovery_scope(self.team.id, report_id, [], target).provisional_repository
            == original
        )
        with patch.object(select_repo, "discovery_candidates", return_value=[target, original]) as candidates:
            assert select_repo.implementation_context_repository(self.team.id, report_id, target) == original
            assert select_repo.implementation_context_repository(self.team.id, report_id, original) is None
            candidates.return_value = [target]
            assert select_repo.implementation_context_repository(self.team.id, report_id, target) is None
            candidates.return_value = [original]
            assert select_repo.implementation_context_repository(self.team.id, report_id, target) is None

    def test_large_private_discovery_grant_keeps_its_source_and_excludes_public_targets(self) -> None:
        private = [f"example/repo-{index:03d}" for index in range(501)]
        source = private[-1]
        Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="321",
            config={"installation_id": 321},
            repository_cache=[
                {"id": index, "full_name": repo, "name": repo.split("/")[1], "private": repo != "example/public"}
                for index, repo in enumerate(["example/public", *private], start=1)
            ],
            repository_cache_updated_at=timezone.now(),
        )
        report = SignalReport.objects.create(team=self.team)
        scope = select_repo.repository_discovery_scope(self.team.id, str(report.pk), [], source)
        targets = select_repo.discovery_targets(self.team.id, scope)
        assert targets.scope.require_private_destination
        assert len(targets.candidates) == 500
        assert source in targets.candidates
        assert "example/public" not in targets.candidates

    def test_cache_entry_outside_github_grant_blocks_public_destination(self) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="321",
            config={"installation_id": 321},
            repository_cache=[{"id": 1, "full_name": "example/sdk", "name": "sdk", "private": False}],
            repository_cache_updated_at=timezone.now(),
        )
        report = SignalReport.objects.create(team=self.team)
        scope = select_repo.repository_discovery_scope(self.team.id, str(report.pk), [], "example/sdk")
        allowed = select_repo.discovery_targets(self.team.id, scope)
        assert allowed.candidates == ["example/sdk"]
        assert not allowed.scope.require_private_destination
        cached = integration.repository_cache_entries.create(
            team=self.team,
            full_name="example/removed",
            readme="Private implementation notes",
            default_branch="main",
            default_branch_sha="sha",
        )
        restricted = select_repo.discovery_targets(self.team.id, allowed.scope)
        assert restricted.candidates == []
        assert restricted.scope.require_private_destination
        cached.delete()
        assert select_repo.discovery_candidates(self.team.id, restricted.scope) == []

    def test_implementation_selector_retries_transient_sandbox_failure(self) -> None:
        error = SandboxRunFailed("Temporarily unavailable", error_type="ProcessTaskTransientError")
        with (
            patch.object(select_repo, "resolve_team_github_integration"),
            patch.object(select_repo, "select_repository", new=AsyncMock(side_effect=error)),
            self.assertRaises(SandboxRunFailed),
        ):
            async_to_sync(select_repo.select_repository_for_team)(
                self.team.id, self.user.id, "context", candidates=["example/app"]
            )

    @parameterized.expand(
        [
            ("invalid_output", ValueError("Invalid selection output")),
            ("sandbox_failed", SandboxRunFailed("Selection run failed", error_type=None)),
        ]
    )
    def test_agent_failure_returns_no_repository(self, _name: str, error: Exception) -> None:
        with patch.object(select_repo, "select_repository", new=AsyncMock(side_effect=error)):
            result = async_to_sync(select_repo.select_repository_for_team)(self.team.id, self.user.id, "context")

        assert result.repository is None
        assert result.autostart_eligible is False
        assert "Choose a repository" in result.reason

    @parameterized.expand(
        [
            ("canceled", asyncio.CancelledError()),
            ("usage_limit", RepoSelectionUsageLimitError("Credits exhausted")),
            ("unexpected", RuntimeError("Unexpected failure")),
        ]
    )
    def test_other_failures_propagate(self, _name: str, error: BaseException) -> None:
        with (
            patch.object(select_repo, "select_repository", new=AsyncMock(side_effect=error)),
            self.assertRaises(type(error)),
        ):
            async_to_sync(select_repo.select_repository_for_team)(self.team.id, self.user.id, "context")

    def test_chokepoint_threads_corrections_into_selection(self):
        select = AsyncMock(return_value=RepoSelectionResult(repository="acme/checkout", reason="ok"))
        runtime = DEFAULT_RUNTIME
        with (
            patch.object(select_repo, "wrong_repo_corrections_block", return_value="- entry") as block,
            patch.object(select_repo, "select_repository", new=select),
            patch.object(select_repo, "resolve_agent_runtime", return_value=runtime),
        ):
            result = async_to_sync(select_repo.select_repository_for_team)(
                self.team.id, self.user.id, "context", source_repository="acme/website"
            )

        assert result.repository == "acme/checkout"
        block.assert_called_once_with(self.team.id)
        assert select.await_args is not None
        assert select.await_args.kwargs["past_corrections"] == "- entry"
        assert select.await_args.kwargs["source_repository"] == "acme/website"
