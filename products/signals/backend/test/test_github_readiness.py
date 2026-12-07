from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, Mock, patch

from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.models.integration import Integration
from posthog.models.integration.github_readiness import GitHubAccessUnavailable, GitHubReadiness, GitHubReadinessStatus
from posthog.models.team.team import Team

from products.signals.backend.github_readiness import (
    check_report_github_readiness,
    enabled_recovery_signals,
    github_blocked_reports,
)
from products.signals.backend.github_readiness_tasks import resume_github_blocked_reports, sweep_github_outage_reports
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalTeamConfig
from products.signals.backend.tasks import sweep_stuck_research_reports
from products.signals.backend.temporal.buffer_backlog import _can_group_signals
from products.signals.backend.temporal.types import SignalData
from products.tasks.backend.facade.github_readiness import get_team_github_readiness


@time_machine.travel("2026-01-01T12:00:00Z", tick=False)
class TestGitHubReadiness(BaseTest):
    @parameterized.expand([(True, True, False), (False, True, False), (True, False, False), (True, True, True)])
    def test_reconnection_recovers_only_recent_blocked_research(
        self, connected: bool, consent: bool, late_blocker: bool
    ) -> None:
        self.organization.is_ai_data_processing_approved = consent
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        blocked = SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.CANDIDATE,
            research_blocked_reason="not_connected",
            research_blocked_at=timezone.now(),
        )
        SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.PENDING_INPUT,
            research_blocked_reason="not_connected",
            research_blocked_at=timezone.now(),
        )
        SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.CANDIDATE,
            research_blocked_reason="not_connected",
            research_blocked_at=timezone.now() - timedelta(hours=48),
        )
        if connected:
            Integration.objects.create(team=self.team, kind="github", integration_id="example-installation")
        client = Mock(start_workflow=AsyncMock())
        with (
            patch("products.signals.backend.github_readiness_tasks.async_connect", new=AsyncMock(return_value=client)),
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=False),
            patch(
                "posthog.models.integration.GitHubIntegration.sync_repository_cache",
                return_value=[{"full_name": "example/app"}],
            ),
        ):
            if late_blocker:
                with (
                    patch.object(
                        resume_github_blocked_reports, "delay", side_effect=resume_github_blocked_reports.run
                    ) as deliver,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    assert not check_report_github_readiness(self.team.id, str(blocked.id), reason="not_connected")
                deliver.assert_called_once_with(self.team.id)
            else:
                resume_github_blocked_reports(self.team.id)
        self.assertEqual(client.start_workflow.await_count, int(connected and consent))
        if connected and consent:
            args, kwargs = client.start_workflow.call_args
            self.assertEqual(args[0], "signal-report-summary")
            self.assertEqual(args[1].report_id, str(blocked.id))
            self.assertTrue(args[1].github_recovery)
            self.assertEqual(kwargs["id"], f"signals-report:{self.team.id}:{blocked.id}")

    def test_recovery_continues_past_a_report_that_is_already_started(self) -> None:
        reports = [
            SignalReport.objects.create(
                team=self.team,
                status=SignalReport.Status.CANDIDATE,
                research_blocked_reason="not_connected",
                research_blocked_at=timezone.now(),
            )
            for _ in range(2)
        ]
        client = Mock(
            start_workflow=AsyncMock(
                side_effect=[WorkflowAlreadyStartedError("example-id", "signal-report-summary"), None]
            )
        )
        with (
            patch("products.signals.backend.github_readiness_tasks.async_connect", new=AsyncMock(return_value=client)),
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=True),
            patch.object(resume_github_blocked_reports, "apply_async") as retry,
        ):
            resume_github_blocked_reports(self.team.id)
            retry_kwargs = retry.call_args.kwargs["kwargs"]
            assert retry_kwargs["retry_report_ids"] == [client.start_workflow.call_args_list[0].args[1].report_id]
            self.organization.is_ai_data_processing_approved = False
            self.organization.save(update_fields=["is_ai_data_processing_approved"])
            assert not check_report_github_readiness(self.team.id, retry_kwargs["retry_report_ids"][0], recovery=True)
        assert {call.args[1].report_id for call in client.start_workflow.call_args_list} == {
            str(report.id) for report in reports
        }

    @parameterized.expand(
        [(GitHubReadinessStatus.NOT_CONNECTED, False), (GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE, True)]
    )
    def test_recovery_scan_stops_before_visiting_reports_while_github_is_down(
        self, status: GitHubReadinessStatus, retries: bool
    ) -> None:
        report = SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.CANDIDATE,
            research_blocked_reason="not_connected",
            research_blocked_at=timezone.now(),
        )
        with (
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=False),
            patch(
                "products.signals.backend.github_readiness_tasks.get_team_github_readiness",
                return_value=GitHubReadiness(status=status),
            ),
            patch("products.signals.backend.github_readiness.capture_research_access_event") as capture,
        ):
            if retries:
                with self.assertRaises(GitHubAccessUnavailable):
                    resume_github_blocked_reports(self.team.id)
            else:
                resume_github_blocked_reports(self.team.id)
        capture.assert_not_called()
        report.refresh_from_db()
        assert report.research_blocked_reason == "not_connected"

    def test_sweep_recovers_quiet_reports_after_a_prolonged_outage(self) -> None:
        outage = GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE
        blocked_at = timezone.now() - timedelta(hours=2)

        def candidate(reason: str | None, *, hours_ago: int = 2) -> SignalReport:
            return SignalReport.objects.create(
                team=self.team,
                status=SignalReport.Status.CANDIDATE,
                research_blocked_reason=reason,
                research_blocked_at=timezone.now() - timedelta(hours=hours_ago) if reason else None,
            )

        recoverable = [candidate(outage), candidate(outage)]
        candidate(None)
        candidate(GitHubReadinessStatus.NOT_CONNECTED)
        candidate(outage, hours_ago=48)
        SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.IN_PROGRESS,
            research_blocked_reason=outage,
            research_blocked_at=blocked_at,
        )
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        client = Mock(start_workflow=AsyncMock())
        with (
            patch.object(sweep_github_outage_reports, "delay", side_effect=sweep_github_outage_reports.run),
            patch.object(resume_github_blocked_reports, "delay", side_effect=resume_github_blocked_reports.run),
            patch.object(
                resume_github_blocked_reports,
                "apply_async",
                side_effect=lambda args=(), kwargs=None, **_: resume_github_blocked_reports.run(
                    *args, **(kwargs or {})
                ),
            ),
            patch("products.signals.backend.github_readiness_tasks.async_connect", new=AsyncMock(return_value=client)),
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=False),
            patch(
                "products.signals.backend.github_readiness_tasks.get_team_github_readiness",
                side_effect=[GitHubReadiness(status=outage), GitHubReadiness(status=GitHubReadinessStatus.READY)],
            ),
        ):
            sweep_stuck_research_reports()
            client.start_workflow.assert_not_awaited()
            with time_machine.travel(timezone.now() + timedelta(minutes=15), tick=False):
                sweep_stuck_research_reports()

        self.assertCountEqual(
            [call.kwargs["id"] for call in client.start_workflow.await_args_list],
            [f"signals-report:{self.team.id}:{report.id}" for report in recoverable],
        )

    def test_sweep_continues_past_an_environment_awaiting_disconnect_confirmation(self) -> None:
        other = Team.objects.create(organization=self.organization)
        episode = uuid4()
        config, _ = SignalTeamConfig.objects.update_or_create(
            team=self.team, defaults={"github_disconnect_id": episode}
        )
        for team in (self.team, other):
            SignalReport.objects.create(
                team=team,
                status=SignalReport.Status.CANDIDATE,
                research_blocked_reason=GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE,
                research_blocked_at=timezone.now(),
            )
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        client = Mock(start_workflow=AsyncMock())
        with (
            patch("products.signals.backend.github_readiness_tasks.SWEEP_TEAM_BATCH_SIZE", 1),
            patch.object(sweep_github_outage_reports, "delay", side_effect=sweep_github_outage_reports.run),
            patch.object(resume_github_blocked_reports, "delay", side_effect=resume_github_blocked_reports.run),
            patch.object(
                resume_github_blocked_reports,
                "apply_async",
                side_effect=lambda args=(), kwargs=None, **_: resume_github_blocked_reports.run(
                    *args, **(kwargs or {})
                ),
            ),
            patch("products.signals.backend.github_readiness_tasks.async_connect", new=AsyncMock(return_value=client)),
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=True),
        ):
            sweep_github_outage_reports()
        client.start_workflow.assert_awaited_once()
        assert client.start_workflow.await_args.args[1].team_id == other.id
        config.refresh_from_db()
        assert config.github_disconnect_id == episode

    def test_returning_to_potential_clears_the_recovery_deadline(self) -> None:
        report = SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.IN_PROGRESS,
            research_blocked_reason="not_connected",
            research_blocked_at=timezone.now(),
        )
        report.save(update_fields=report.transition_to(SignalReport.Status.POTENTIAL, reset_weight=True))
        report.refresh_from_db()
        assert (report.research_blocked_reason, report.research_blocked_at) == (None, None)

    def test_recovery_respects_source_scout_and_scanner_controls(self) -> None:
        scanner_id = "00000000-0000-4000-8000-000000000001"
        SignalScoutConfig.objects.for_team(self.team.id).create(
            team_id=self.team.id, skill_name="example-scout", enabled=True, emit=True
        )
        cases = [
            ("error_tracking", {}, True),
            ("linear", {}, False),
            ("signals_scout", {"skill_name": "example-scout"}, True),
            ("signals_scout", {"skill_name": "disabled-scout"}, False),
            ("replay_vision", {"scanner_id": scanner_id}, True),
            ("replay_vision", {"scanner_id": "invalid"}, False),
        ]
        signals = [
            SignalData(
                signal_id=str(index),
                source_product=product,
                source_type="example",
                source_id=str(index),
                content="Synthetic investigation evidence",
                weight=1,
                timestamp=timezone.now(),
                extra=extra,
            )
            for index, (product, extra, _) in enumerate(cases)
        ]
        fresh = replace(signals[0], observed_at=timezone.now() - timedelta(hours=47, minutes=59))
        stale = replace(signals[0], observed_at=timezone.now() - timedelta(hours=48))
        with (
            patch(
                "products.signals.backend.github_readiness.SignalSourceConfig.is_source_enabled",
                side_effect=lambda team_id, product, source_type: product != "linear",
            ),
            patch("products.signals.backend.github_readiness.signal_emitting_scanner_ids", return_value={scanner_id}),
        ):
            assert enabled_recovery_signals(self.team.id, [stale, signals[1]], operator_rerun=True) == [stale]
            assert enabled_recovery_signals(self.team.id, [*signals, fresh, stale]) == [
                *[signal for signal, (_, _, enabled) in zip(signals, cases) if enabled],
                fresh,
            ]

    def test_verified_readiness_retries_an_unloaded_repository_cache(self) -> None:
        Integration.objects.create(team=self.team, kind="github", integration_id="test-installation", config={})
        with patch(
            "posthog.models.integration.GitHubIntegration.sync_repository_cache",
            return_value=[{"full_name": "example/app"}],
        ):
            assert get_team_github_readiness(self.team.id, verify=True).status == "ready"

    @parameterized.expand(
        [
            ({}, [{"full_name": "example/app"}], "", "ready"),
            ({}, [], "", "no_repositories"),
            ({"installation_unavailable_since": 1}, [], "", "reconnect_required"),
            ({}, [{"full_name": "example/app"}], "TOKEN_REFRESH_FAILED", "temporarily_unavailable"),
        ]
    )
    def test_cached_readiness_does_not_treat_loading_errors_as_reconnection(
        self, config, repositories, error, expected
    ):
        Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="test-installation",
            config=config,
            repository_cache=repositories,
            repository_cache_updated_at=timezone.now(),
            errors=error,
        )
        assert get_team_github_readiness(self.team.id).status == expected

    @parameterized.expand([(False, False), (True, True)])
    def test_missing_github_blocks_only_ineligible_research(self, eligible: bool, expected: bool) -> None:
        report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.CANDIDATE)
        with patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=eligible):
            assert check_report_github_readiness(self.team.id, str(report.id)) is expected
            assert _can_group_signals(self.team.id) is expected
        report.refresh_from_db()
        assert report.status == SignalReport.Status.CANDIDATE
        assert report.first_visible_at is None
        assert report.research_blocked_reason == (None if eligible else "not_connected")

    def test_recovery_is_future_only_and_does_not_extend_deadline(self) -> None:
        with time_machine.travel("2026-10-01T12:00:00Z", tick=False):
            report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.CANDIDATE)
            historical = SignalReport.objects.create(team=self.team, status=SignalReport.Status.PENDING_INPUT)
            with patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=False):
                assert not check_report_github_readiness(self.team.id, str(report.id))
            report.refresh_from_db()
            first_blocked_at = report.research_blocked_at
            assert first_blocked_at == timezone.now()
            assert set(SignalReport.objects.filter(github_blocked_reports()).values_list("id", flat=True)) == {
                report.id
            }
        with time_machine.travel("2026-10-02T12:00:00Z", tick=False):
            with patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=False):
                assert not check_report_github_readiness(self.team.id, str(report.id))
            report.refresh_from_db()
            assert report.research_blocked_at == first_blocked_at
        with time_machine.travel("2026-10-03T11:59:59Z", tick=False):
            assert SignalReport.objects.filter(github_blocked_reports(), id=report.id).exists()
        with time_machine.travel("2026-10-03T12:00:00Z", tick=False):
            assert not SignalReport.objects.filter(github_blocked_reports()).exists()
            assert not check_report_github_readiness(self.team.id, str(report.id), recovery=True)
        historical.refresh_from_db()
        assert historical.status == SignalReport.Status.PENDING_INPUT
