"""Tests for the project profile tools and inventory aggregator.

Layered top-down: builder source-readers → `compute_project_profile` end-to-end →
`get_project_profile` cache-hit / cache-miss paths.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from parameterized import parameterized

from posthog.integrations import SOURCE_MARKER_CONFIG_KEY
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.models.scoping import team_scope
from posthog.models.team.team import Team
from posthog.models.user import User

from products.actions.backend.facade.testing import create_action, update_action
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts_platform.backend.facade import testing as platform_testing
from products.business_knowledge.backend.models.knowledge_chunk import KnowledgeChunk
from products.business_knowledge.backend.models.knowledge_document import KnowledgeDocument
from products.business_knowledge.backend.models.knowledge_source import KnowledgeSource
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.facade.testing import create_dashboard
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.models import (
    SignalProjectProfile,
    SignalReport,
    SignalScoutConfig,
    SignalScoutRun,
    SignalSourceConfig,
)
from products.signals.backend.scout_harness.lazy_seed import canonical_precheck_queries
from products.signals.backend.scout_harness.profile import INVENTORY_SOURCE_VERSION, Inventory, build_inventory
from products.signals.backend.scout_harness.profile.builders import (
    RECENT_ACTIVITY_WINDOW_DAYS,
    REVIEWER_CORRECTIONS_WINDOW_DAYS,
    SCOUT_FLEET_EMITTED_LOOKBACK_DAYS,
    TOP_EVENTS_LOOKBACK_DAYS,
    _business_knowledge,
    _emit_eligibility,
    _existing_inbox_reports,
    _external_data_sources,
    _integrations,
    _product_intents,
    _products_in_use,
    _project_context,
    _recent_actions,
    _recent_activity,
    _recent_alerts,
    _recent_cohorts,
    _recent_dashboards,
    _recent_experiments,
    _recent_feature_flags,
    _recent_hog_flows,
    _recent_hog_functions,
    _recent_notebooks,
    _recent_reviewer_corrections,
    _recent_surveys,
    _scout_fleet,
    _signal_source_configs,
    _top_events,
    build_surfaces,
)
from products.signals.backend.scout_harness.profile.schema import ScoutFleetEntry
from products.signals.backend.scout_harness.tools.emit import emit_eligibility, emit_eligibility_for_run
from products.signals.backend.scout_harness.tools.profile import (
    PROFILE_TTL,
    compute_project_profile,
    get_project_profile,
    refresh_project_profile_surfaces,
)
from products.signals.backend.tasks import build_signal_project_profile, warm_signal_project_profiles
from products.skills.backend.models.skills import LLMSkill
from products.surveys.backend.models import Survey
from products.warehouse_sources.backend.facade.models import ExternalDataJob, ExternalDataSchema, ExternalDataSource
from products.workflows.backend.facade.testing import create_workflow_for_test

BUILDERS = "products.signals.backend.scout_harness.profile.builders"
PROFILE_TOOL = "products.signals.backend.scout_harness.tools.profile"


class TestProjectContext(BaseTest):
    def test_returns_product_description_and_app_urls(self) -> None:
        self.team.app_urls = ["https://app.example.com", "https://docs.example.com"]
        self.team.save()
        self.team.project.product_description = "A demo SaaS for testing"
        self.team.project.save()
        result = _project_context(self.team)
        assert result == {
            "product_description": "A demo SaaS for testing",
            "app_urls": ["https://app.example.com", "https://docs.example.com"],
        }

    def test_null_product_description_when_unset(self) -> None:
        self.team.project.product_description = None
        self.team.project.save()
        self.team.app_urls = []
        self.team.save()
        result = _project_context(self.team)
        assert result == {"product_description": None, "app_urls": []}

    def test_strips_blank_product_description(self) -> None:
        # A blank-string description should surface as null so the agent doesn't read
        # an empty string as "I have a product description, it's just empty."
        self.team.project.product_description = "   "
        self.team.project.save()
        result = _project_context(self.team)
        assert result["product_description"] is None

    def test_filters_empty_app_urls(self) -> None:
        self.team.app_urls = ["https://app.example.com", "", None]
        self.team.save()
        result = _project_context(self.team)
        assert result["app_urls"] == ["https://app.example.com"]


class TestProductsInUse(BaseTest):
    def test_returns_keys_with_truthy_values_sorted(self) -> None:
        self.team.has_completed_onboarding_for = {"product_analytics": True, "session_replay": True, "surveys": False}
        self.team.save()
        assert _products_in_use(self.team) == ["product_analytics", "session_replay"]

    def test_empty_when_field_is_null(self) -> None:
        self.team.has_completed_onboarding_for = None
        self.team.save()
        assert _products_in_use(self.team) == []

    def test_handles_non_dict_field_gracefully(self) -> None:
        # Defensive: if the JSON field somehow holds a non-dict value, return [] rather than raise.
        self.team.has_completed_onboarding_for = ["product_analytics"]
        self.team.save()
        assert _products_in_use(self.team) == []


class TestProductIntents(BaseTest):
    def test_returns_intents_for_team_only(self) -> None:
        ProductIntent.objects.create(team=self.team, product_type="error_tracking")
        # Other team's intent should not appear.
        other = self.organization.teams.create(name="other")
        ProductIntent.objects.create(team=other, product_type="data_warehouse")
        result = _product_intents(self.team)
        assert [r["product_type"] for r in result] == ["error_tracking"]

    def test_carries_activated_at_when_set(self) -> None:
        intent = ProductIntent.objects.create(team=self.team, product_type="experiments")
        when = timezone.now()
        ProductIntent.objects.filter(id=intent.id).update(activated_at=when)
        result = _product_intents(self.team)
        assert result[0]["activated_at"] is not None


class TestIntegrations(BaseTest):
    def test_lists_integrations_by_kind(self) -> None:
        Integration.objects.create(team=self.team, kind="github", config={})
        Integration.objects.create(team=self.team, kind="slack", config={})
        result = _integrations(self.team)
        assert sorted(r["kind"] for r in result) == ["github", "slack"]

    def test_skips_warehouse_source_rows(self) -> None:
        Integration.objects.create(team=self.team, kind="slack", config={})
        Integration.objects.create(team=self.team, kind="github", config={SOURCE_MARKER_CONFIG_KEY: "Github"})
        result = _integrations(self.team)
        assert [r["kind"] for r in result] == ["slack"]

    def test_does_not_leak_config_or_sensitive_config(self) -> None:
        # Defensive: integration config/sensitive_config can hold tokens; only kind + created_at
        # should reach the agent.
        Integration.objects.create(
            team=self.team,
            kind="slack",
            config={"workspace_id": "T123"},
            sensitive_config={"access_token": "xoxb-secret"},
        )
        result = _integrations(self.team)
        assert "config" not in result[0]
        assert "sensitive_config" not in result[0]


class TestExternalDataSources(BaseTest):
    def test_excludes_deleted_rows(self) -> None:
        ExternalDataSource.objects.create(team=self.team, source_type="Stripe", status="Running", prefix="stripe_")
        ExternalDataSource.objects.create(
            team=self.team, source_type="Hubspot", status="Running", prefix="hub_", deleted=True
        )
        result = _external_data_sources(self.team)
        assert [r["source_type"] for r in result] == ["Stripe"]

    def test_carries_status_and_prefix(self) -> None:
        ExternalDataSource.objects.create(team=self.team, source_type="Postgres", status="Failed", prefix="pg_")
        result = _external_data_sources(self.team)
        assert result[0]["status"] == "Failed"
        assert result[0]["prefix"] == "pg_"

    def test_last_run_at_none_when_never_completed_a_sync(self) -> None:
        # A source stuck in `Running` that has never completed a sync must read as `last_run_at=None`
        # so a scout can tell it apart from a healthy source — `status` alone conflates the two. Only
        # a `Completed` job counts; a `Running` job present here must not populate `last_run_at`.
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="BigQuery", status="Running", prefix="bq_"
        )
        ExternalDataJob.objects.create(team=self.team, pipeline=source, status=ExternalDataJob.Status.RUNNING)
        result = _external_data_sources(self.team)
        assert result[0]["last_run_at"] is None
        assert result[0]["latest_error"] is None

    def test_surfaces_last_run_at_and_latest_error(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="Stripe", status="Completed", prefix="stripe_"
        )
        job = ExternalDataJob.objects.create(team=self.team, pipeline=source, status=ExternalDataJob.Status.COMPLETED)
        ExternalDataSchema.objects.create(
            team=self.team, source=source, name="charges", latest_error="permission denied for table charges"
        )
        result = _external_data_sources(self.team)
        assert result[0]["last_run_at"] == job.created_at.isoformat()
        assert result[0]["latest_error"] == "permission denied for table charges"


class TestSignalSourceConfigs(BaseTest):
    def test_splits_enabled_and_disabled(self) -> None:
        SignalSourceConfig.objects.create(
            team=self.team,
            source_product=SignalSourceConfig.SourceProduct.ERROR_TRACKING,
            source_type=SignalSourceConfig.SourceType.ISSUE,
            enabled=True,
        )
        SignalSourceConfig.objects.create(
            team=self.team,
            source_product=SignalSourceConfig.SourceProduct.LINEAR,
            source_type=SignalSourceConfig.SourceType.TICKET,
            enabled=False,
        )
        result = _signal_source_configs(self.team)
        assert len(result["enabled"]) == 1
        assert result["enabled"][0]["source_product"] == "error_tracking"
        assert len(result["disabled"]) == 1
        assert result["disabled"][0]["source_product"] == "linear"


class TestEmitEligibility(BaseTest):
    def _scout_run(self, *, emit: bool) -> SignalScoutRun:
        Task, TaskRun = apps.get_model("tasks", "Task"), apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(team=self.team, title="scout", description="d")
        task_run = TaskRun.objects.create(team=self.team, task=task)
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-general", emit=emit)
        return SignalScoutRun.objects.create(
            team=self.team,
            task_run=task_run,
            scout_config=config,
            skill_name="signals-scout-general",
            skill_version=1,
        )

    def test_can_emit_when_ai_approved_and_source_on(self) -> None:
        # Default org has AI processing approved; scout source is fail-open (no disabled row).
        result = _emit_eligibility(self.team)
        assert result["ai_processing_approved"] is True
        assert result["source_enabled"] is True
        assert result["can_emit"] is True
        assert result["blocking_reason"] is None
        assert result["remediation"] is None
        # What a profile row stores can't answer for one scout's config — the endpoint re-derives it.
        assert result["scout_emit_enabled"] is None

    def test_dry_run_scout_cannot_emit_though_the_team_gates_pass(self) -> None:
        # The relapse this guards: the team gates pass, so the stored profile said `can_emit=true`,
        # and the scout only learned at write time that its own config discards everything. Asking
        # with the run in hand has to return the gate the write will actually apply.
        run = self._scout_run(emit=False)
        baseline = _emit_eligibility(self.team)
        assert baseline["can_emit"] is True

        result = emit_eligibility(team=self.team, run=run)
        assert result["scout_emit_enabled"] is False
        assert result["can_emit"] is False
        assert result["blocking_reason"] == "scout_emit_disabled"
        assert result["remediation"] and "emit" in result["remediation"]

    def test_emitting_scout_reads_the_team_baseline(self) -> None:
        result = emit_eligibility(team=self.team, run=self._scout_run(emit=True))
        assert result["scout_emit_enabled"] is True
        assert result["can_emit"] is True
        assert result["blocking_reason"] is None

    def test_team_gate_still_blocks_an_emitting_scout(self) -> None:
        # Gate order matters: the per-scout toggle is checked first, so an emitting scout on a team
        # without AI consent must still report the team gate rather than a clean pass.
        run = self._scout_run(emit=True)
        self.team.organization.is_ai_data_processing_approved = False
        self.team.organization.save()

        result = emit_eligibility(team=self.team, run=run)
        assert result["scout_emit_enabled"] is True
        assert result["can_emit"] is False
        assert result["blocking_reason"] == "ai_processing_not_approved"

    def test_run_whose_config_is_gone_fails_closed(self) -> None:
        run = self._scout_run(emit=True)
        assert run.scout_config is not None
        run.scout_config.delete()

        result = emit_eligibility(team=self.team, run=run)
        # Unknown rather than False: there is no config left to read the toggle off.
        assert result["scout_emit_enabled"] is None
        assert result["can_emit"] is False
        assert result["blocking_reason"] == "scout_config_missing"

    def test_eligibility_for_run_ignores_another_teams_run(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = self._scout_run(emit=False)

        assert emit_eligibility_for_run(team_id=other.id, run_id=str(run.id)) is None
        # Resolvable on its own team, so the None above is the team check and not a broken lookup.
        assert emit_eligibility_for_run(team_id=self.team.id, run_id=str(run.id)) is not None

    def test_blocked_with_remediation_when_ai_not_approved(self) -> None:
        # Mutate through team.organization — the exact instance the builder reads — so the change is
        # visible regardless of Django's per-instance FK caching.
        self.team.organization.is_ai_data_processing_approved = False
        self.team.organization.save()
        result = _emit_eligibility(self.team)
        assert result["ai_processing_approved"] is False
        assert result["can_emit"] is False
        # The remediation must be actionable, not a bare reason code — this is the reported symptom.
        assert result["remediation"] and "AI data processing" in result["remediation"]

    def test_blocked_with_remediation_when_source_disabled(self) -> None:
        SignalSourceConfig.objects.create(
            team=self.team,
            source_product=SignalSourceConfig.SourceProduct.SIGNALS_SCOUT,
            source_type=SignalSourceConfig.SourceType.CROSS_SOURCE_ISSUE,
            enabled=False,
        )
        result = _emit_eligibility(self.team)
        assert result["source_enabled"] is False
        assert result["can_emit"] is False
        assert result["remediation"] and "source" in result["remediation"]


class TestScoutFleet(BaseTest):
    def _config(self, skill_name: str, *, with_skill: bool = True, **kwargs: object) -> SignalScoutConfig:
        # A config only dispatches when a live skill backs it, so seed one unless the test is
        # exercising the orphaned-config case.
        if with_skill:
            LLMSkill.objects.create(team=self.team, name=skill_name, description="d", body="b")
        return SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name, **kwargs)

    def _run(self, team: Team, skill_name: str, **kwargs: object) -> SignalScoutRun:
        Task, TaskRun = apps.get_model("tasks", "Task"), apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(team=team, title="scout", description="d")
        task_run = TaskRun.objects.create(team=team, task=task)
        return SignalScoutRun.objects.create(
            team=team, task_run=task_run, skill_name=skill_name, skill_version=1, **kwargs
        )

    def test_splits_enabled_and_disabled_carrying_schedule_and_emit_posture(self) -> None:
        last_run = timezone.now() - timedelta(hours=3)
        self._config("signals-scout-logs", enabled=True, run_interval_minutes=720, last_run_at=last_run)
        self._config("signals-scout-apm", enabled=False, emit=False, run_cron_schedule="0 9 * * *")

        result = _scout_fleet(self.team)

        assert [entry["skill_name"] for entry in result["enabled"]] == ["signals-scout-logs"]
        assert result["enabled"][0]["run_interval_minutes"] == 720
        assert result["enabled"][0]["emit"] is True
        assert result["enabled"][0]["last_run_at"] == last_run.isoformat()
        assert [entry["skill_name"] for entry in result["disabled"]] == ["signals-scout-apm"]
        assert result["disabled"][0]["emit"] is False
        assert result["disabled"][0]["run_cron_schedule"] == "0 9 * * *"
        assert result["disabled"][0]["not_running_reason"] == "turned_off"

    def test_enabled_config_whose_skill_cannot_dispatch_is_not_reported_as_running(self) -> None:
        # The coordinator dispatches only configs whose skill is live, so an enabled config
        # backed by a deleted skill never runs. Reporting it as enabled would tell a reading
        # scout the surface is covered when nothing is watching it.
        self._config("signals-scout-logs", with_skill=False, enabled=True)
        self._config("signals-scout-apm", enabled=True)

        result = _scout_fleet(self.team)

        assert [entry["skill_name"] for entry in result["enabled"]] == ["signals-scout-apm"]
        assert result["enabled"][0]["not_running_reason"] is None
        assert [entry["skill_name"] for entry in result["disabled"]] == ["signals-scout-logs"]
        assert result["disabled"][0]["not_running_reason"] == "skill_unavailable"

    def test_withheld_scout_is_absent_from_both_buckets(self) -> None:
        # The profile is readable with `signal_scout:read`, so listing a withheld scout even as
        # not-running would disclose an unreleased scout's name to the team it's held back from.
        self._config("signals-scout-unreleased")
        self._config("signals-scout-apm")

        with patch(
            "products.signals.backend.scout_harness.profile.builders.withheld_skills_for_team",
            return_value={"signals-scout-unreleased"},
        ):
            result = _scout_fleet(self.team)

        assert [entry["skill_name"] for entry in result["enabled"]] == ["signals-scout-apm"]
        assert result["disabled"] == []

    def test_operator_disabled_scout_is_distinguishable_from_an_undispatchable_one(self) -> None:
        self._config("signals-scout-logs", enabled=False)

        entry = _scout_fleet(self.team)["disabled"][0]

        assert entry["not_running_reason"] == "turned_off"

    def test_system_paused_scout_is_not_reported_as_operator_intent(self) -> None:
        config = self._config("signals-scout-logs", enabled=False)
        config.status = SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        config.pause_reason = SignalScoutConfig.PauseReason.NO_OUTPUT
        config.save(update_fields=["status", "pause_reason"])

        entry = _scout_fleet(self.team)["disabled"][0]

        assert entry["not_running_reason"] == "auto_paused"
        assert entry["pause_reason"] == "no_output"
        # The entry must survive the forbid-extra inventory schema, or `build_inventory()`
        # raises and no profile on the team can refresh.
        ScoutFleetEntry.model_validate(entry)

    @parameterized.expand(
        [
            ("signal_channel_finding", {"emitted_count": 2}, True),
            ("authored_report", {"emitted_report_ids": [str(uuid4())]}, True),
            ("edited_report", {"edited_report_ids": [str(uuid4())]}, True),
            ("produced_nothing", {"emitted_count": 0}, False),
        ]
    )
    def test_last_emitted_at_counts_output_on_either_channel(
        self, _name: str, run_kwargs: dict[str, object], expect_emitted: bool
    ) -> None:
        # The whole canonical fleet is report-channel, so resolving this off `emitted_count`
        # alone would report every specialist as never having emitted.
        self._config("signals-scout-logs")
        self._run(self.team, "signals-scout-logs", **run_kwargs)

        entry = _scout_fleet(self.team)["enabled"][0]

        assert (entry["last_emitted_at"] is not None) is expect_emitted

    def test_last_emitted_at_ignores_runs_older_than_the_lookback(self) -> None:
        self._config("signals-scout-logs")
        stale = self._run(self.team, "signals-scout-logs", emitted_count=1)
        SignalScoutRun.all_teams.filter(pk=stale.pk).update(
            created_at=timezone.now() - timedelta(days=SCOUT_FLEET_EMITTED_LOOKBACK_DAYS + 1)
        )

        entry = _scout_fleet(self.team)["enabled"][0]

        assert entry["last_emitted_at"] is None

    @parameterized.expand(
        [
            ("own_query", {"precheck_query": "SELECT 1"}, "config"),
            ("disabled", {"precheck_query": "SELECT 1", "precheck_disabled": True}, None),
            ("no_query", {}, None),
        ]
    )
    def test_carries_precheck_state(self, _name: str, config_kwargs: dict[str, Any], source: str | None) -> None:
        last_run = timezone.now() - timedelta(days=5)
        checked = timezone.now() - timedelta(minutes=10)
        self._config(
            "signals-scout-logs",
            last_run_at=last_run,
            last_precheck_at=checked,
            last_precheck_outcome=SignalScoutConfig.PrecheckOutcome.SKIP,
            **config_kwargs,
        )

        entry = _scout_fleet(self.team)["enabled"][0]

        assert entry["precheck_source"] == source
        assert (entry["last_precheck_outcome"], entry["last_precheck_at"]) == ("skip", checked.isoformat())
        assert entry["last_run_at"] == last_run.isoformat()
        ScoutFleetEntry.model_validate(entry)

    def test_team_isolated(self) -> None:
        other = Team.objects.create(organization=self.organization, name="other")
        LLMSkill.objects.create(team=other, name="signals-scout-logs", description="d", body="b")
        SignalScoutConfig.objects.create(team=other, skill_name="signals-scout-logs")
        self._config("signals-scout-apm")
        self._run(other, "signals-scout-apm", emitted_count=3)

        result = _scout_fleet(self.team)

        assert [entry["skill_name"] for entry in result["enabled"]] == ["signals-scout-apm"]
        # The other team's emitting run must not resolve onto this team's identically-named scout.
        assert result["enabled"][0]["last_emitted_at"] is None


class TestExistingInboxReports(BaseTest):
    def test_groups_by_status_excluding_deleted_and_suppressed(self) -> None:
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.POTENTIAL)
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.POTENTIAL)
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.DELETED)
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.SUPPRESSED)
        result = _existing_inbox_reports(self.team)
        assert result["total"] == 3
        by_status = {row["status"]: row["count"] for row in result["by_status"]}
        assert by_status == {"potential": 2, "ready": 1}

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        SignalReport.objects.create(team=other, status=SignalReport.Status.READY)
        result = _existing_inbox_reports(self.team)
        assert result["total"] == 0


class TestRecentDashboards(BaseTest):
    def test_orders_by_last_accessed_desc(self) -> None:
        create_dashboard(team_id=self.team.id, name="old", last_accessed_at=timezone.now() - timedelta(hours=2))
        create_dashboard(team_id=self.team.id, name="new", last_accessed_at=timezone.now())
        result = _recent_dashboards(self.team)
        assert [r["name"] for r in result] == ["new", "old"]

    def test_excludes_deleted(self) -> None:
        create_dashboard(team_id=self.team.id, name="live", last_accessed_at=timezone.now())
        create_dashboard(team_id=self.team.id, name="gone", deleted=True, last_accessed_at=timezone.now())
        result = _recent_dashboards(self.team)
        assert [r["name"] for r in result] == ["live"]

    def test_excludes_never_accessed(self) -> None:
        # last_accessed_at null = never opened — surfacing it as "recent" would lie.
        create_dashboard(team_id=self.team.id, name="accessed", last_accessed_at=timezone.now())
        create_dashboard(team_id=self.team.id, name="never")  # last_accessed_at = null
        result = _recent_dashboards(self.team)
        assert [r["name"] for r in result] == ["accessed"]

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        create_dashboard(team_id=other.id, name="other-team", last_accessed_at=timezone.now())
        result = _recent_dashboards(self.team)
        assert result == []


class TestRecentSurveys(BaseTest):
    def test_caps_at_recent_entity_limit_and_orders_by_updated_at(self) -> None:
        for i in range(7):
            Survey.objects.create(team=self.team, name=f"s{i}", type=Survey.SurveyType.POPOVER)
        result = _recent_surveys(self.team)
        assert result["total_count"] == 7
        assert len(result["recent"]) == 5  # RECENT_ENTITY_LIMIT

    def test_active_count_excludes_drafts_stopped_and_archived(self) -> None:
        # Only `running` should count as active. Draft = no start_date; stopped = end_date in past;
        # scheduled = start_date in the future.
        now = timezone.now()
        Survey.objects.create(team=self.team, name="running", type="popover", start_date=now - timedelta(days=1))
        Survey.objects.create(
            team=self.team,
            name="stopped",
            type="popover",
            start_date=now - timedelta(days=2),
            end_date=now - timedelta(hours=1),
        )
        Survey.objects.create(team=self.team, name="draft", type="popover")
        Survey.objects.create(team=self.team, name="archived", type="popover", start_date=now, archived=True)
        Survey.objects.create(team=self.team, name="scheduled", type="popover", start_date=now + timedelta(days=1))
        result = _recent_surveys(self.team)
        assert result["total_count"] == 5
        assert result["active_count"] == 1

    def test_status_field_derivation(self) -> None:
        now = timezone.now()
        Survey.objects.create(team=self.team, name="r", type="popover", start_date=now - timedelta(days=1))
        Survey.objects.create(team=self.team, name="d", type="popover")
        Survey.objects.create(
            team=self.team,
            name="s",
            type="popover",
            start_date=now - timedelta(days=2),
            end_date=now - timedelta(hours=1),
        )
        Survey.objects.create(team=self.team, name="a", type="popover", archived=True)
        result = _recent_surveys(self.team)
        statuses = {row["name"]: row["status"] for row in result["recent"]}
        assert statuses == {"r": "running", "d": "draft", "s": "stopped", "a": "archived"}

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        Survey.objects.create(team=other, name="x", type="popover")
        result = _recent_surveys(self.team)
        assert result == {"total_count": 0, "active_count": 0, "recent": []}


class TestRecentFeatureFlags(BaseTest):
    def test_total_active_counts_and_recent_ordering(self) -> None:
        FeatureFlag.objects.create(team=self.team, key="a", name="A", active=True, created_by=self.user)
        FeatureFlag.objects.create(team=self.team, key="b", name="B", active=False, created_by=self.user)
        FeatureFlag.objects.create(team=self.team, key="c", name="C", active=True, deleted=True, created_by=self.user)
        # `d` is archived (always disabled) — hidden from the live roster by default, so it
        # must not be counted here either.
        FeatureFlag.objects.create(team=self.team, key="d", name="D", active=False, archived=True, created_by=self.user)
        result = _recent_feature_flags(self.team)
        # `c` is soft-deleted and `d` is archived — both excluded from total.
        assert result["total_count"] == 2
        assert result["active_count"] == 1
        keys = {row["key"] for row in result["recent"]}
        assert keys == {"a", "b"}

    def test_falls_back_to_key_when_name_blank(self) -> None:
        FeatureFlag.objects.create(team=self.team, key="my-flag", name="", active=True, created_by=self.user)
        result = _recent_feature_flags(self.team)
        assert result["recent"][0]["name"] == "my-flag"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        FeatureFlag.objects.create(team=other, key="x", name="X", active=True, created_by=self.user)
        result = _recent_feature_flags(self.team)
        assert result["total_count"] == 0


class TestRecentExperiments(BaseTest):
    def _flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(team=self.team, key=key, name=key, active=True, created_by=self.user)

    def test_running_count_only_counts_started_unfinished_unarchived(self) -> None:
        now = timezone.now()
        create_experiment(
            team_id=self.team.id,
            name="running",
            feature_flag_id=self._flag("ff-r").id,
            start_date=now - timedelta(days=1),
        )
        create_experiment(team_id=self.team.id, name="draft", feature_flag_id=self._flag("ff-d").id)
        create_experiment(
            team_id=self.team.id,
            name="stopped",
            feature_flag_id=self._flag("ff-s").id,
            start_date=now - timedelta(days=10),
            end_date=now - timedelta(days=1),
        )
        create_experiment(
            team_id=self.team.id, name="archived", feature_flag_id=self._flag("ff-a").id, start_date=now, archived=True
        )
        result = _recent_experiments(self.team)
        assert result["total_count"] == 4
        assert result["running_count"] == 1
        statuses = {row["name"]: row["status"] for row in result["recent"]}
        assert statuses == {
            "running": "running",
            "draft": "draft",
            "stopped": "stopped",
            "archived": "archived",
        }

    def test_carries_feature_flag_key_for_cross_reference(self) -> None:
        create_experiment(team_id=self.team.id, name="exp", feature_flag_id=self._flag("my-exp-flag").id)
        result = _recent_experiments(self.team)
        assert result["recent"][0]["feature_flag_key"] == "my-exp-flag"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        create_experiment(
            team_id=other.id,
            name="x",
            feature_flag_id=FeatureFlag.objects.create(team=other, key="o", created_by=self.user).id,
        )
        result = _recent_experiments(self.team)
        assert result["total_count"] == 0


class TestRecentAlerts(BaseTest):
    def _insight(self, name: str = "i") -> Insight:
        return Insight.objects.create(team=self.team, name=name)

    def test_total_and_enabled_counts(self) -> None:
        AlertConfiguration.objects.create(team=self.team, insight=self._insight("a"), name="on", enabled=True)
        AlertConfiguration.objects.create(team=self.team, insight=self._insight("b"), name="off", enabled=False)
        with team_scope(self.team.id):
            platform_testing.create_configuration(
                team_id=self.team.id,
                name="no insight row",
                source_kind="insight",
                source_config={"insight_id": self._insight("c").id},
                check_interval_minutes=1440,
                owner="platform",
                legacy_configuration_id=None,
            )
        result = _recent_alerts(self.team)
        assert result["total_count"] == 3
        assert result["enabled_count"] == 2
        assert {row["name"] for row in result["recent"]} == {"on", "off", "no insight row"}

    def test_orders_by_created_at_desc(self) -> None:
        # AlertConfiguration has no `updated_at` (CreatedMetaFields only) — sort uses
        # created_at, which captures the high-signal "alert was newly configured" moment.
        first = AlertConfiguration.objects.create(team=self.team, insight=self._insight("a"), name="first")
        AlertConfiguration.objects.filter(id=first.id).update(created_at=timezone.now() - timedelta(days=2))
        AlertConfiguration.objects.create(team=self.team, insight=self._insight("b"), name="second")
        result = _recent_alerts(self.team)
        assert [r["name"] for r in result["recent"]] == ["second", "first"]

    def test_redacts_a_url_embedded_in_the_name(self) -> None:
        AlertConfiguration.objects.create(
            team=self.team,
            insight=self._insight("a"),
            name="Paging https://hooks.example.com/services/T0/B0/s3cr3t",
        )
        row = _recent_alerts(self.team)["recent"][0]
        assert row["name"] == "Paging hooks.example.com"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        AlertConfiguration.objects.create(team=other, insight=Insight.objects.create(team=other, name="i"), name="x")
        result = _recent_alerts(self.team)
        assert result["total_count"] == 0


class TestRecentHogFunctions(BaseTest):
    def test_total_enabled_counts_and_excludes_deleted(self) -> None:
        HogFunction.objects.create(team=self.team, name="a", enabled=True, type="destination", hog="")
        HogFunction.objects.create(team=self.team, name="b", enabled=False, type="transformation", hog="")
        HogFunction.objects.create(team=self.team, name="c", enabled=True, type="destination", deleted=True, hog="")
        result = _recent_hog_functions(self.team)
        assert result["total_count"] == 2
        assert result["enabled_count"] == 1

    def test_carries_type_and_kind_for_orientation(self) -> None:
        HogFunction.objects.create(
            team=self.team, name="dest", enabled=True, type="destination", kind="webhook", hog=""
        )
        result = _recent_hog_functions(self.team)
        row = result["recent"][0]
        assert row["type"] == "destination"
        assert row["kind"] == "webhook"

    def test_redacts_a_webhook_url_embedded_in_the_name(self) -> None:
        # An alert destination is named "<product> — <alert> (<kind>) → Webhook <url>",
        # and the URL path and query hold the channel credential.
        HogFunction.objects.create(
            team=self.team,
            name="Error tracking — Checkout errors (issue created) → Webhook "
            "https://hooks.example.com/services/T0/B0/s3cr3t?token=s3cr3t",
            enabled=True,
            type="destination",
            hog="",
        )
        row = _recent_hog_functions(self.team)["recent"][0]
        assert row["name"] == "Error tracking — Checkout errors (issue created) → Webhook hooks.example.com"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        HogFunction.objects.create(team=other, name="x", enabled=True, type="destination", hog="")
        result = _recent_hog_functions(self.team)
        assert result["total_count"] == 0


class TestRecentHogFlows(BaseTest):
    def test_total_active_counts_excludes_archived(self) -> None:
        create_workflow_for_test(team_id=self.team.id, name="draft", status="draft")
        create_workflow_for_test(team_id=self.team.id, name="active", status="active")
        create_workflow_for_test(team_id=self.team.id, name="archived", status="archived")
        result = _recent_hog_flows(self.team)
        assert result["total_count"] == 3
        assert result["active_count"] == 2  # everything except archived

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        create_workflow_for_test(team_id=other.id, name="x", status="active")
        result = _recent_hog_flows(self.team)
        assert result["total_count"] == 0


class TestRecentNotebooks(BaseTest):
    def test_orders_by_last_modified_at_desc_and_caps_at_limit(self) -> None:
        for i in range(7):
            Notebook.objects.create(team=self.team, title=f"n{i}")
        result = _recent_notebooks(self.team)
        assert result["total_count"] == 7
        assert len(result["recent"]) == 5

    def test_excludes_deleted(self) -> None:
        Notebook.objects.create(team=self.team, title="live")
        Notebook.objects.create(team=self.team, title="gone", deleted=True)
        result = _recent_notebooks(self.team)
        assert result["total_count"] == 1
        assert result["recent"][0]["title"] == "live"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        Notebook.objects.create(team=other, title="x")
        result = _recent_notebooks(self.team)
        assert result == {"total_count": 0, "recent": []}


class TestRecentCohorts(BaseTest):
    def test_orders_by_created_at_desc(self) -> None:
        old = Cohort.objects.create(team=self.team, name="old", created_by=self.user)
        Cohort.objects.filter(id=old.id).update(created_at=timezone.now() - timedelta(days=3))
        Cohort.objects.create(team=self.team, name="new", created_by=self.user)
        result = _recent_cohorts(self.team)
        assert [r["name"] for r in result["recent"]] == ["new", "old"]

    def test_carries_is_static_and_count(self) -> None:
        Cohort.objects.create(team=self.team, name="static", is_static=True, count=42, created_by=self.user)
        result = _recent_cohorts(self.team)
        row = result["recent"][0]
        assert row["is_static"] is True
        assert row["count"] == 42

    def test_excludes_deleted_and_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        Cohort.objects.create(team=self.team, name="kept", created_by=self.user)
        Cohort.objects.create(team=self.team, name="gone", deleted=True, created_by=self.user)
        Cohort.objects.create(team=other, name="other-team", created_by=self.user)
        result = _recent_cohorts(self.team)
        assert result["total_count"] == 1
        assert result["recent"][0]["name"] == "kept"


class TestRecentActions(BaseTest):
    def test_orders_by_updated_at_desc(self) -> None:
        a = create_action(team=self.team, name="a", created_by=self.user)
        update_action(a, updated_at=timezone.now() - timedelta(days=1))
        create_action(team=self.team, name="b", created_by=self.user)
        result = _recent_actions(self.team)
        assert [r["name"] for r in result["recent"]] == ["b", "a"]

    def test_excludes_deleted(self) -> None:
        create_action(team=self.team, name="kept", created_by=self.user)
        create_action(team=self.team, name="gone", deleted=True, created_by=self.user)
        result = _recent_actions(self.team)
        assert result["total_count"] == 1
        assert result["recent"][0]["name"] == "kept"

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        create_action(team=other, name="x", created_by=self.user)
        result = _recent_actions(self.team)
        assert result["total_count"] == 0


class TestRecentActivity(BaseTest):
    def _log(
        self,
        *,
        scope: str,
        team=None,
        user=None,
        created_at=None,
        was_impersonated: bool | None = False,
        is_system: bool | None = False,
        activity: str = "updated",
    ) -> ActivityLog:
        # Direct create with `created_at=...` works because the model uses
        # `default=timezone.now` rather than `auto_now_add` — lets us backdate rows
        # to test the windowing without a follow-up `.update()` dance.
        return ActivityLog.objects.create(
            team_id=(team or self.team).id,
            user=user,
            activity=activity,
            scope=scope,
            item_id="x",
            was_impersonated=was_impersonated,
            is_system=is_system,
            created_at=created_at or timezone.now(),
        )

    def test_groups_scopes_by_edit_count_descending(self) -> None:
        self._log(scope="FeatureFlag")
        self._log(scope="FeatureFlag")
        self._log(scope="FeatureFlag")
        self._log(scope="Survey")
        result = _recent_activity(self.team)
        assert result["window_days"] == RECENT_ACTIVITY_WINDOW_DAYS
        assert [row["scope"] for row in result["by_scope"]] == ["FeatureFlag", "Survey"]
        assert [row["edits"] for row in result["by_scope"]] == [3, 1]

    def test_distinct_user_count_and_last_edit_per_scope(self) -> None:
        u1 = self._make_user("u1@example.com")
        u2 = self._make_user("u2@example.com")
        # Two users, three edits — `users` should be 2, not 3.
        first = self._log(scope="Experiment", user=u1)
        ActivityLog.objects.filter(id=first.id).update(created_at=timezone.now() - timedelta(days=2))
        self._log(scope="Experiment", user=u2)
        last = self._log(scope="Experiment", user=u2)
        result = _recent_activity(self.team)
        row = next(r for r in result["by_scope"] if r["scope"] == "Experiment")
        assert row["edits"] == 3
        assert row["users"] == 2
        # `last_edit` reflects the most recent row in the window.
        assert row["last_edit"] is not None
        assert row["last_edit"] == last.created_at.isoformat()

    def test_excludes_impersonated_and_system_rows(self) -> None:
        # The partial index treats both flags as required-False; we mirror that.
        self._log(scope="Survey")  # counted
        self._log(scope="Survey", was_impersonated=True)
        self._log(scope="Survey", is_system=True)
        self._log(scope="Survey", was_impersonated=None)
        self._log(scope="Survey", is_system=None)
        result = _recent_activity(self.team)
        survey = next(r for r in result["by_scope"] if r["scope"] == "Survey")
        assert survey["edits"] == 1

    def test_excludes_rows_outside_window(self) -> None:
        old = self._log(scope="Cohort")
        ActivityLog.objects.filter(id=old.id).update(
            created_at=timezone.now() - timedelta(days=RECENT_ACTIVITY_WINDOW_DAYS + 1),
        )
        recent = self._log(scope="Cohort")
        result = _recent_activity(self.team)
        cohort = next(r for r in result["by_scope"] if r["scope"] == "Cohort")
        assert cohort["edits"] == 1
        assert cohort["last_edit"] == recent.created_at.isoformat()

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        self._log(scope="FeatureFlag", team=other)
        result = _recent_activity(self.team)
        assert result == {"window_days": RECENT_ACTIVITY_WINDOW_DAYS, "by_scope": []}

    def test_empty_when_no_activity(self) -> None:
        # A quiet team should return the section with no rows — distinguishable from
        # an exception (which would propagate; profile build has no defensive wrapping
        # at this layer for indexed Postgres readers).
        result = _recent_activity(self.team)
        assert result == {"window_days": RECENT_ACTIVITY_WINDOW_DAYS, "by_scope": []}

    def _make_user(self, email: str) -> User:
        return User.objects.create(email=email, distinct_id=email)


class TestRecentReviewerCorrections(BaseTest):
    def _log_correction(self, *, team=None, created_at=None, detail=None, activity="suggested_reviewers_changed"):
        return ActivityLog.objects.create(
            team_id=(team or self.team).id,
            activity=activity,
            scope="SignalReport",
            item_id=str(uuid4()),
            was_impersonated=False,
            is_system=False,
            created_at=created_at or timezone.now(),
            detail=detail
            if detail is not None
            else {
                "name": "Report title",
                "changes": [
                    {
                        "type": "SignalReport",
                        "action": "changed",
                        "field": "suggested_reviewers",
                        "before": ["alice"],
                        "after": ["bob"],
                    }
                ],
            },
        )

    def test_parses_corrections_and_excludes_noise(self) -> None:
        correction = self._log_correction()
        # None of these are reviewer corrections: other activity on the same scope,
        # another team's correction, and a correction outside the window.
        self._log_correction(activity="updated")
        other = self.organization.teams.create(name="other")
        self._log_correction(team=other)
        self._log_correction(created_at=timezone.now() - timedelta(days=REVIEWER_CORRECTIONS_WINDOW_DAYS + 1))

        result = _recent_reviewer_corrections(self.team)
        assert result["window_days"] == REVIEWER_CORRECTIONS_WINDOW_DAYS
        (row,) = result["corrections"]
        assert row == {
            "report_id": str(correction.item_id),
            "report_title": "Report title",
            "before": ["alice"],
            "after": ["bob"],
            "removal_reason": None,
            "removal_reason_reviewers": [],
            "at": correction.created_at.isoformat(),
        }

    def test_malformed_detail_degrades_to_empty_lists(self) -> None:
        self._log_correction(detail={})
        result = _recent_reviewer_corrections(self.team)
        (row,) = result["corrections"]
        assert row["before"] == []
        assert row["after"] == []
        assert row["report_title"] is None


class TestBusinessKnowledge(BaseTest):
    def test_returns_zeroed_section_when_no_sources(self) -> None:
        result = _business_knowledge(self.team)
        assert result == {
            "total_count": 0,
            "ready_count": 0,
            "document_count": 0,
            "chunk_count": 0,
            "recent": [],
        }

    def test_counts_ready_sources_and_aggregates_docs_and_chunks(self) -> None:
        ready = KnowledgeSource.objects.create(team=self.team, name="Docs", source_type="text", status="ready")
        processing = KnowledgeSource.objects.create(team=self.team, name="URLs", source_type="url", status="processing")
        # doc1 carries 2 chunks — guards against join inflation in the shared aggregate.
        doc1 = KnowledgeDocument.objects.create(team=self.team, source=ready, stable_id="d1")
        doc2 = KnowledgeDocument.objects.create(team=self.team, source=ready, stable_id="d2")
        KnowledgeDocument.objects.create(team=self.team, source=processing, stable_id="d3")
        # Tombstoned doc (and its chunk) must not count toward searchable volume.
        tombstoned = KnowledgeDocument.objects.create(
            team=self.team, source=ready, stable_id="d4", tombstoned_at=timezone.now()
        )
        for i in range(2):
            KnowledgeChunk.objects.create(
                id=uuid4(), team=self.team, source=ready, document=doc1, ordinal=i, content="c", char_count=1
            )
        KnowledgeChunk.objects.create(
            id=uuid4(), team=self.team, source=ready, document=doc2, ordinal=0, content="c", char_count=1
        )
        KnowledgeChunk.objects.create(
            id=uuid4(), team=self.team, source=ready, document=tombstoned, ordinal=0, content="c", char_count=1
        )

        result = _business_knowledge(self.team)
        assert result["total_count"] == 2
        assert result["ready_count"] == 1
        assert result["document_count"] == 3
        assert result["chunk_count"] == 3
        assert len(result["recent"]) == 2
        assert result["recent"][0]["name"] in ("Docs", "URLs")

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        KnowledgeSource.objects.create(team=other, name="Other", source_type="text", status="ready")
        result = _business_knowledge(self.team)
        assert result["total_count"] == 0


class TestTopEvents(BaseTest):
    @patch("products.signals.backend.scout_harness.profile.builders.execute_hogql_query")
    def test_rows_carry_window_days_and_windowed_timestamps(self, mock_query: MagicMock) -> None:
        # Every count/timestamp is over a rolling window, not lifetime — the row must carry
        # `window_days` and window-scoped timestamp keys so a scout can't misread a thin
        # in-window count (e.g. during a capture gap) as a genuinely low-volume project.
        seen = datetime(2026, 7, 1, tzinfo=UTC)
        mock_query.return_value = SimpleNamespace(results=[["$pageview", 207000, 12000, 40, 30, seen, seen]])

        assert _top_events(self.team) == [
            {
                "window_days": TOP_EVENTS_LOOKBACK_DAYS,
                "event": "$pageview",
                "count": 207000,
                "distinct_users": 12000,
                "recent_24h_count": 40,
                "recent_24h_users": 30,
                "first_seen_in_window": seen.isoformat(),
                "last_seen_in_window": seen.isoformat(),
            }
        ]


class TestSurfaces(ClickhouseTestMixin, BaseTest):
    def test_every_shipped_default_runs_and_reads_a_quiet_surface_as_not_in_use(self) -> None:
        # An empty project: a backstop row (surveys) or a bad placeholder binding would read as in use.
        surfaces = build_surfaces(self.team)

        assert set(surfaces) == set(canonical_precheck_queries())
        assert {name: (entry["source"], entry["in_use"]) for name, entry in surfaces.items()} == dict.fromkeys(
            surfaces, ("skill_default", False)
        )

    def test_an_event_outside_top_events_still_marks_its_surface_in_use(self) -> None:
        _create_event(
            team=self.team, event="$csp_violation", distinct_id="d1", timestamp=timezone.now() - timedelta(days=2)
        )
        flush_persons_and_events()

        entry = build_surfaces(self.team)["signals-scout-csp-violations"]

        assert (entry["in_use"], entry["source"], entry["row_count"]) == (True, "skill_default", 1)
        assert entry["evaluated_at"] is not None

    @parameterized.expand(
        [
            ("rows", SimpleNamespace(columns=["n"], results=[[3]]), True, "skill_default", 1),
            ("no_rows", SimpleNamespace(columns=["n"], results=[]), False, "skill_default", 0),
            ("zero_count", SimpleNamespace(columns=["n"], results=[[0]]), False, "skill_default", 1),
            ("query_error", RuntimeError("clickhouse down"), None, "query_error", None),
        ]
    )
    def test_reads_rows_as_the_acting_user_and_survives_a_failed_query(
        self, _name, response, in_use, source, row_count
    ) -> None:
        with (
            patch(f"{BUILDERS}.canonical_precheck_queries", return_value={"signals-scout-x": "SELECT 1"}),
            patch(
                "products.signals.backend.scout_harness.precheck.execute_hogql_query", side_effect=[response]
            ) as query,
        ):
            surfaces = build_surfaces(self.team)

        assert surfaces["signals-scout-x"]["in_use"] is in_use
        assert (surfaces["signals-scout-x"]["source"], surfaces["signals-scout-x"]["row_count"]) == (source, row_count)
        # With no user, every access-scoped `system.*` and warehouse table reads as empty.
        assert query.call_args.kwargs["user"] == self.user

    def test_withheld_scout_is_absent(self) -> None:
        queries = {"signals-scout-unreleased": "SELECT 1", "signals-scout-x": "SELECT 1"}
        with (
            patch(f"{BUILDERS}.canonical_precheck_queries", return_value=queries),
            patch(f"{BUILDERS}.withheld_skills_for_team", return_value={"signals-scout-unreleased"}),
            patch(
                "products.signals.backend.scout_harness.precheck.execute_hogql_query",
                return_value=SimpleNamespace(columns=["n"], results=[[1]]),
            ),
        ):
            surfaces = build_surfaces(self.team)

        assert list(surfaces) == ["signals-scout-x"]


class TestBuildInventory(BaseTest):
    def test_returns_a_validated_inventory_with_all_sections(self) -> None:
        inventory = build_inventory(self.team)
        assert isinstance(inventory, Inventory)
        assert set(inventory.model_dump().keys()) == {
            "project_context",
            "products_in_use",
            "product_intents",
            "integrations",
            "external_data_sources",
            "signal_source_configs",
            "emit_eligibility",
            "scout_fleet",
            "existing_inbox_reports",
            "recent_activity",
            "recent_reviewer_corrections",
            "recent_dashboards",
            "recent_surveys",
            "recent_feature_flags",
            "recent_experiments",
            "recent_alerts",
            "recent_hog_functions",
            "recent_hog_flows",
            "recent_notebooks",
            "recent_cohorts",
            "recent_actions",
            "business_knowledge",
            "top_events",
            "surfaces",
        }

    def test_persisted_payload_revalidates_against_the_schema(self) -> None:
        # The stored jsonb is the dumped model; round-tripping it back through `Inventory`
        # is the contract the scout skills rely on, so guard that the dump stays valid.
        profile = compute_project_profile(team=self.team)
        Inventory.model_validate(profile.payload["inventory"])


class TestComputeProjectProfile(BaseTest):
    def test_persists_a_new_row_with_inventory_payload(self) -> None:
        profile = compute_project_profile(team=self.team)
        assert profile.source_version == INVENTORY_SOURCE_VERSION
        assert "inventory" in profile.payload
        # Row exists in the DB and points back to this team.
        row = SignalProjectProfile.objects.get(id=profile.profile_id)
        assert row.team_id == self.team.id

    def test_expires_at_is_ttl_after_computed_at(self) -> None:
        profile = compute_project_profile(team=self.team)
        row = SignalProjectProfile.objects.get(id=profile.profile_id)
        delta = row.expires_at - row.computed_at
        # Allow small slack for the two `timezone.now()` calls in the build path.
        assert PROFILE_TTL - timedelta(seconds=2) < delta < PROFILE_TTL + timedelta(seconds=2)

    @parameterized.expand(
        [
            ("compute", lambda team: compute_project_profile(team=team)),
            ("compute_deferred_surfaces", lambda team: compute_project_profile(team=team, defer_surfaces=True)),
            ("refresh_without_a_row", lambda team: refresh_project_profile_surfaces(team_id=team.id)),
        ]
    )
    def test_builds_the_inventory_outside_the_transaction(self, _name: str, build: Callable[[Team], Any]) -> None:
        outer_depth = len(connection.atomic_blocks)
        depths: list[int] = []

        def record_depth(team: Team, **kwargs: Any) -> Inventory:
            depths.append(len(connection.atomic_blocks))
            return build_inventory(team, **kwargs)

        with (
            patch(f"{PROFILE_TOOL}.build_inventory", side_effect=record_depth),
            patch("products.signals.backend.tasks.build_signal_project_profile.delay"),
        ):
            build(self.team)
        assert depths == [outer_depth]
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1


class TestGetProjectProfile(BaseTest):
    def test_returns_existing_fresh_profile_without_recomputing(self) -> None:
        first = compute_project_profile(team=self.team)
        # Second call hits the cache — we should get the same row id back.
        second = get_project_profile(team_id=self.team.id)
        assert second is not None and second.profile_id == first.profile_id
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1

    def test_recomputes_when_cached_row_is_expired(self) -> None:
        stale = compute_project_profile(team=self.team)
        # Backdate the row's expires_at to force a cache miss.
        SignalProjectProfile.objects.filter(id=stale.profile_id).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        fresh = get_project_profile(team_id=self.team.id)
        assert fresh is not None and fresh.profile_id != stale.profile_id
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 2

    def test_recomputes_when_source_version_does_not_match(self) -> None:
        old = compute_project_profile(team=self.team)
        # Simulate a schema bump by retagging the row to a stale version.
        SignalProjectProfile.objects.filter(id=old.profile_id).update(source_version="v0_legacy")
        fresh = get_project_profile(team_id=self.team.id)
        assert fresh is not None and fresh.profile_id != old.profile_id
        assert fresh.source_version == INVENTORY_SOURCE_VERSION

    def test_team_isolated(self) -> None:
        other = self.organization.teams.create(name="other")
        compute_project_profile(team=other)
        # Calling for self.team shouldn't return the other team's profile — it should
        # build a fresh one for self.team.
        result = get_project_profile(team_id=self.team.id)
        assert result is not None
        row = SignalProjectProfile.objects.get(id=result.profile_id)
        assert row.team_id == self.team.id

    def test_force_refresh_rebuilds_even_when_cache_is_fresh(self) -> None:
        cached = compute_project_profile(team=self.team)
        # Default fetch hits the cache — same row.
        sanity = get_project_profile(team_id=self.team.id)
        assert sanity is not None and sanity.profile_id == cached.profile_id
        # `force_refresh=True` skips the cache and the post-lock re-check, persisting a
        # second row even though the first is still well within TTL.
        fresh = get_project_profile(team_id=self.team.id, force_refresh=True)
        assert fresh is not None and fresh.profile_id != cached.profile_id
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 2

    @parameterized.expand([("no_row", False), ("row_on_an_older_schema", True)])
    def test_lazy_build_false_returns_none_on_cache_miss_without_building(
        self, _name: str, seed_old_schema_row: bool
    ) -> None:
        # Read-only callers (untrusted, CSRF-reachable GETs) pass `lazy_build=False` so a
        # miss returns None instead of running the inventory build + persisting a row.
        if seed_old_schema_row:
            old = compute_project_profile(team=self.team)
            SignalProjectProfile.objects.filter(id=old.profile_id).update(source_version="v0_legacy")
        rows_before = SignalProjectProfile.objects.filter(team=self.team).count()
        result = get_project_profile(team_id=self.team.id, lazy_build=False)
        assert result is None
        assert SignalProjectProfile.objects.filter(team=self.team).count() == rows_before

    def test_background_build_lets_a_read_only_caller_find_a_profile(self) -> None:
        assert get_project_profile(team_id=self.team.id, lazy_build=False) is None
        build_signal_project_profile(self.team.id)
        result = get_project_profile(team_id=self.team.id, lazy_build=False)
        assert result is not None and result.stale is False
        sources = {entry["source"] for entry in result.payload["inventory"]["surfaces"].values()}
        assert sources and "deferred" not in sources

    @parameterized.expand(
        [
            ("recent_answers", "recent", True),
            ("answers_older_than_the_copy_window", "old", False),
            ("failed_queries", "failed", False),
            ("no_row", None, False),
        ]
    )
    def test_cache_miss_read_defers_surface_queries_to_a_background_build(
        self, _name: str, seed: str | None, copies_stored: bool
    ) -> None:
        cache.clear()
        stored = {}
        if seed is not None:
            with (
                patch(f"{BUILDERS}.run_precheck_query", side_effect=RuntimeError("query failed"))
                if seed == "failed"
                else nullcontext()
            ):
                old = compute_project_profile(team=self.team)
            payload = old.payload
            if seed == "old":
                answered_at = (timezone.now() - 3 * PROFILE_TTL).isoformat()
                for entry in payload["inventory"]["surfaces"].values():
                    entry["evaluated_at"] = answered_at
            SignalProjectProfile.objects.filter(id=old.profile_id).update(
                expires_at=timezone.now() - timedelta(minutes=1), payload=payload
            )
            stored = payload["inventory"]["surfaces"]
        with (
            patch(f"{BUILDERS}.run_precheck_query", side_effect=AssertionError("surface query on a read")),
            patch("products.signals.backend.tasks.build_signal_project_profile.delay") as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = get_project_profile(team_id=self.team.id)
        assert result is not None
        surfaces = result.payload["inventory"]["surfaces"]
        assert set(surfaces) == set(canonical_precheck_queries())
        if copies_stored:
            assert surfaces == stored
        else:
            assert {entry["source"] for entry in surfaces.values()} == {"deferred"}
        mock_delay.assert_called_once_with(self.team.id)

    def test_background_build_fills_surfaces_on_the_read_row_and_skips_a_duplicate(self) -> None:
        cache.clear()
        with patch("products.signals.backend.tasks.build_signal_project_profile.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                read = get_project_profile(team_id=self.team.id)
            assert read is not None
            build_signal_project_profile(self.team.id)
        row = SignalProjectProfile.objects.get(team=self.team)
        assert str(row.id) == read.profile_id
        assert "deferred" not in {entry["source"] for entry in row.payload["inventory"]["surfaces"].values()}
        with patch(f"{BUILDERS}.run_precheck_query", side_effect=AssertionError("duplicate surface query")):
            build_signal_project_profile(self.team.id)

    @parameterized.expand([("queued", None, 1), ("broker_down", ConnectionError("broker down"), 2)])
    def test_cache_hit_with_deferred_surfaces_queues_a_build_without_failing_the_read(
        self, _name: str, delay_error: Exception | None, expected_enqueues: int
    ) -> None:
        cache.clear()
        cached = compute_project_profile(team=self.team, defer_surfaces=True)
        cache.clear()
        with patch(
            "products.signals.backend.tasks.build_signal_project_profile.delay", side_effect=delay_error
        ) as mock_delay:
            first = get_project_profile(team_id=self.team.id)
            get_project_profile(team_id=self.team.id)
        assert first is not None and first.profile_id == cached.profile_id
        assert mock_delay.call_count == expected_enqueues

    def test_force_refresh_queues_a_surface_build_inside_the_dedupe_window(self) -> None:
        cache.clear()
        with (
            patch("products.signals.backend.tasks.build_signal_project_profile.delay") as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            get_project_profile(team_id=self.team.id)
            get_project_profile(team_id=self.team.id, force_refresh=True)
        assert mock_delay.call_count == 2

    @parameterized.expand([("fresh", timedelta(minutes=30), False), ("expired", -timedelta(days=1), True)])
    def test_lazy_build_false_returns_newest_row_whatever_its_age(
        self, _name: str, expires_in: timedelta, stale: bool
    ) -> None:
        cached = compute_project_profile(team=self.team)
        SignalProjectProfile.objects.filter(id=cached.profile_id).update(expires_at=timezone.now() + expires_in)
        result = get_project_profile(team_id=self.team.id, lazy_build=False)
        assert result is not None and result.profile_id == cached.profile_id
        assert result.stale is stale
        # No new row — the read-only path served the cache.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1


class TestWarmProjectProfiles(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()

    def _team_with_profiles(self, name: str, *rows: tuple[str, timedelta]) -> Team:
        team = self.organization.teams.create(name=name)
        for version, age in rows:
            row = SignalProjectProfile.objects.unscoped().create(
                team=team, expires_at=timezone.now() - age + PROFILE_TTL, source_version=version, payload={}
            )
            SignalProjectProfile.objects.unscoped().filter(id=row.id).update(computed_at=timezone.now() - age)
        return team

    def test_builds_a_current_profile_only_for_active_teams_without_one(self) -> None:
        bumped = self._team_with_profiles("bumped", ("v0_legacy", timedelta(hours=2)))
        current = self._team_with_profiles(
            "current", ("v0_legacy", timedelta(hours=3)), (INVENTORY_SOURCE_VERSION, timedelta(hours=2))
        )
        inactive = self._team_with_profiles("inactive", ("v0_legacy", timedelta(days=8)))
        with patch(
            "products.signals.backend.tasks.build_signal_project_profile.delay",
            side_effect=build_signal_project_profile,
        ):
            warm_signal_project_profiles()
        warmed = get_project_profile(team_id=bumped.id, lazy_build=False)
        assert warmed is not None and warmed.source_version == INVENTORY_SOURCE_VERSION
        assert SignalProjectProfile.objects.unscoped().filter(team=inactive).count() == 1
        assert SignalProjectProfile.objects.unscoped().filter(team=current).count() == 2

    def test_queues_at_most_one_batch_most_recently_active_first(self) -> None:
        older = self._team_with_profiles("older", ("v0_legacy", timedelta(days=2)))
        newer = self._team_with_profiles("newer", ("v0_legacy", timedelta(hours=1)))
        with (
            patch("products.signals.backend.tasks._PROFILE_WARM_BATCH_SIZE", 1),
            patch(
                "products.signals.backend.tasks.build_signal_project_profile.delay",
                side_effect=build_signal_project_profile,
            ),
        ):
            warm_signal_project_profiles()
        assert get_project_profile(team_id=newer.id, lazy_build=False) is not None
        assert get_project_profile(team_id=older.id, lazy_build=False) is None
