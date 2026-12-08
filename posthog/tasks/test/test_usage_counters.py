from datetime import UTC, date, datetime, timedelta, timezone
from itertools import product

import time_machine
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.tasks import usage_report
from posthog.usage_counters import (
    COUNTER_FLAG_NAMES,
    PLAN_DEFERRED_COUNTERS,
    SHADOW_FAILURES,
    UsageCounter,
    UsageCounterCaller,
    UsageCounterComparisonRows,
    UsageCounterMode,
    UsageCounterPlan,
    UsageCounterService,
    UsageRecordTotal,
    UsageRecordTotals,
    _mode_cache,
    resolve_modes,
    validate_usage_record_window,
)
from posthog.utils import DayRange

from products.tasks.backend.facade.billing import SandboxComputeUsageByTeam

SANDBOX_COMPUTE_RESOURCE_KEYS = (
    "teams_with_sandbox_compute_cpu_millicore_seconds_in_period",
    "teams_with_sandbox_compute_memory_mib_seconds_in_period",
    "teams_with_ai_compute_credits_used_in_period",
)


class TestUsageRecordQuery(SimpleTestCase):
    @parameterized.expand(
        [
            ("shadow", UsageCounterMode.REALTIME, "cdp_billable_invocations", 3),
            ("authoritative", UsageCounterMode.REALTIME, "workflow_emails_sent", 3),
            ("shadow_with_zero_total", UsageCounterMode.REALTIME, "cdp_billable_invocations", 0),
            ("all_shadow", UsageCounterMode.BOTH, "cdp_billable_invocations", 3),
        ]
    )
    def test_invalid_units_only_fail_authoritative_counters(
        self, _name: str, email_mode: UsageCounterMode, invalid_key: str, emails: int
    ) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        plan = UsageCounterPlan(
            period=period,
            caller="usage_reports_v2",
            modes={UsageCounter.CDP_INVOCATIONS: UsageCounterMode.BOTH, UsageCounter.WORKFLOW_EMAILS: email_mode},
            complete=True,
        )
        rows = [(1, "org-a", "cdp_billable_invocations", "invocations", 9)]
        if emails:
            rows.append((1, "org-a", "workflow_emails_sent", "invocations", emails))
        rows.append((1, "org-a", invalid_key, "bytes", 25))
        failures_before = SHADOW_FAILURES.labels(caller="usage_reports_v2", stage="validation")._value.get()
        with (
            patch("posthog.tasks.usage_report.sync_execute", return_value=rows) as scan,
            patch(
                "posthog.tasks.usage_report.get_teams_with_cdp_billable_invocations_in_period", return_value=[(1, 12)]
            ),
            patch("posthog.tasks.usage_report.get_teams_with_workflow_emails_sent_in_period", return_value=[(1, 5)]),
        ):
            service = UsageCounterService()
            if invalid_key == "workflow_emails_sent":
                with self.assertRaisesRegex(ValueError, "Unexpected unit 'bytes'.*workflow_emails_sent"):
                    service.fetch_report(period, plan=plan)
            else:
                report = service.fetch_report(period, plan=plan)
                assert report.counts[UsageCounter.CDP_INVOCATIONS] == [(1, 12)]
                assert report.counts[UsageCounter.WORKFLOW_EMAILS] == (
                    [(1, 5)] if email_mode == UsageCounterMode.BOTH else [(1, emails)] if emails else []
                )
                assert report.counter_comparisons == {
                    "workflow_emails_sent_in_period": UsageCounterComparisonRows(
                        legacy_by_team={1: 5}, realtime_by_team={1: {"org-a": emails}} if emails else {}
                    )
                }
                assert (
                    SHADOW_FAILURES.labels(caller="usage_reports_v2", stage="validation")._value.get()
                    == failures_before + 1
                )
        scan.assert_called_once()

    @parameterized.expand(
        [
            ("events", "events"),
            ("session_replay_recordings", "recordings"),
            ("cdp_billable_invocations", "invocations"),
            ("feature_flag_requests", "requests"),
        ]
    )
    def test_reads_quantities_in_the_producer_unit(self, usage_key: str, unit: str) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        with patch("posthog.tasks.usage_report.sync_execute", return_value=[(1, "org-a", usage_key, unit, 25)]):
            assert usage_report.get_usage_records_in_period(
                period, (usage_key,), "usage_reports_v2"
            ) == UsageRecordTotals(
                totals=[UsageRecordTotal(team_id=1, organization_id="org-a", usage_key=usage_key, quantity=25)]
            )

    @parameterized.expand([("incorrect_unit", False), ("mixed_units", True)])
    def test_omits_all_totals_for_a_key_with_incompatible_units(self, _name: str, mixed: bool) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        rows = [(1, "org-a", "cdp_billable_invocations", "bytes", 25)]
        if mixed:
            rows.insert(0, (1, "org-a", "cdp_billable_invocations", "invocations", 10))
        with patch("posthog.tasks.usage_report.sync_execute", return_value=rows) as scan:
            result = usage_report.get_usage_records_in_period(period, ("cdp_billable_invocations",), "usage_reports_v2")
        assert result.totals == []
        assert result.errors == {
            "cdp_billable_invocations": "Unexpected unit 'bytes' for usage key 'cdp_billable_invocations'; expected 'invocations'"
        }
        scan.assert_called_once()


class TestUsageCounterReport(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        _mode_cache.clear()
        self.addCleanup(_mode_cache.clear)
        self.legacy = {counter: Mock(return_value=[]) for counter in UsageCounter}
        self.records = Mock(return_value=UsageRecordTotals(totals=[]))
        self.exceptions = Mock(side_effect=lambda begin, end: ({}, self.legacy[UsageCounter.EXCEPTIONS](begin, end)))
        self.events = Mock(side_effect=lambda begin, end, **kwargs: self.legacy[UsageCounter.EVENTS](begin, end))
        self.logs_retention = Mock(
            side_effect=lambda begin, end: {"30d": self.legacy[UsageCounter.LOGS_RETENTION_30D_BYTES](begin, end)}
        )
        self.sandbox_compute = Mock(
            side_effect=lambda begin, end: SandboxComputeUsageByTeam(
                credits=self.legacy[UsageCounter.SANDBOX_COMPUTE_CREDITS](begin, end),
                cpu_millicore_seconds=[],
                memory_mib_seconds=[],
            )
        )
        patches = {
            "get_teams_with_logs_retention_bytes_in_period": self.logs_retention,
            "get_teams_with_logs_retention_byte_days_in_period": self.legacy[UsageCounter.LOGS_RETENTION_BYTE_DAYS],
            "get_teams_with_billable_sandbox_compute_usage_in_period": self.sandbox_compute,
            "get_teams_with_rows_synced_in_period": self.legacy[UsageCounter.ROWS_SYNCED],
            "get_teams_with_free_historical_rows_synced_in_period": self.legacy[
                UsageCounter.FREE_HISTORICAL_ROWS_SYNCED
            ],
            "get_teams_with_rows_exported_in_period": self.legacy[UsageCounter.ROWS_EXPORTED],
            "get_teams_with_logs_bytes_in_period": self.legacy[UsageCounter.LOGS_BYTES],
            "get_teams_with_ai_credits_used_in_period": self.legacy[UsageCounter.AI_CREDITS],
            "get_teams_with_signals_credits_used_in_period": self.legacy[UsageCounter.SIGNALS_CREDITS],
            "get_teams_with_signals_spend_credits_used_in_period": self.legacy[UsageCounter.SIGNALS_SPEND_CREDITS],
            "get_teams_with_posthog_code_credits_used_in_period": self.legacy[UsageCounter.POSTHOG_CODE_CREDITS],
            "get_teams_with_replay_vision_credits_used_in_period": self.legacy[UsageCounter.REPLAY_VISION_CREDITS],
            "get_teams_with_billable_event_count_in_period": self.events,
            "get_teams_with_billable_enhanced_persons_event_count_in_period": Mock(
                side_effect=lambda begin, end, **kwargs: self.legacy[UsageCounter.ENHANCED_PERSON_EVENTS](begin, end)
            ),
            "get_teams_with_recording_count_in_period": Mock(
                side_effect=lambda begin, end, snapshot_source: self.legacy[
                    UsageCounter.RECORDINGS if snapshot_source == "web" else UsageCounter.MOBILE_RECORDINGS
                ](begin, end)
            ),
            "get_teams_with_mobile_billable_recording_count_in_period": self.legacy[
                UsageCounter.MOBILE_BILLABLE_RECORDINGS
            ],
            "get_teams_with_survey_responses_count_in_period": self.legacy[UsageCounter.SURVEY_RESPONSES],
            "get_teams_with_ai_event_count_in_period": self.legacy[UsageCounter.AI_EVENTS],
            "get_teams_with_ai_overage_bytes_in_period": self.legacy[UsageCounter.AI_OVERAGE_BYTES],
            "get_teams_with_exceptions_captured_in_period": self.exceptions,
            "get_teams_with_cdp_billable_invocations_in_period": self.legacy[UsageCounter.CDP_INVOCATIONS],
            "get_teams_with_feature_flag_requests_count_in_period": Mock(
                side_effect=lambda begin, end, kind: self.legacy[
                    {
                        usage_report.FlagRequestType.DECIDE: UsageCounter.FEATURE_FLAG_REQUESTS,
                        usage_report.FlagRequestType.LOCAL_EVALUATION: (
                            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS
                        ),
                        usage_report.FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED: (
                            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_NOT_MODIFIED_REQUESTS
                        ),
                    }[kind]
                ](begin, end)
            ),
            "get_teams_with_workflow_emails_sent_in_period": self.legacy[UsageCounter.WORKFLOW_EMAILS],
            "get_teams_with_workflow_push_sent_in_period": self.legacy[UsageCounter.WORKFLOW_PUSH],
            "get_teams_with_workflow_sms_sent_in_period": self.legacy[UsageCounter.WORKFLOW_SMS],
            "get_teams_with_workflow_billable_invocations_in_period": self.legacy[UsageCounter.WORKFLOW_INVOCATIONS],
            "get_usage_records_in_period": self.records,
        }
        patcher = patch.multiple(usage_report, **patches)
        patcher.start()
        self.addCleanup(patcher.stop)

    @parameterized.expand([("counts", False, False), ("zero", True, False), ("comparison_failure", False, True)])
    @override_settings(USAGE_COUNTER_REALTIME_MODES="")
    def test_fetch_report_uses_resolved_plan_and_preserves_legacy_counts(
        self, _name: str, empty: bool, fails: bool
    ) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        rows = (
            []
            if empty
            else [
                UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="cdp_billable_invocations", quantity=4),
                UsageRecordTotal(team_id=2, organization_id="org-a", usage_key="cdp_billable_invocations", quantity=5),
            ]
        )
        records_query = self.records
        records_query.return_value = UsageRecordTotals(totals=rows)
        records_query.side_effect = RuntimeError("unavailable") if fails else None
        legacy_query = self.legacy[UsageCounter.CDP_INVOCATIONS]
        legacy_query.return_value = [(1, 12)]
        email_query = self.legacy[UsageCounter.WORKFLOW_EMAILS]
        email_query.return_value = [(1, 3)]
        service = UsageCounterService()
        failures_before = SHADOW_FAILURES.labels(caller="usage_reports_v2", stage="scan")._value.get()
        with patch(
            "posthoganalytics.get_feature_flag",
            side_effect=lambda name, distinct_id: "both" if name.endswith("cdp-invocations") else "legacy",
        ) as flag:
            plan = service.resolve_plan(period, complete=True)
            flag.side_effect = None
            flag.return_value = "legacy"
            report = service.fetch_report(period, plan=plan)
            assert flag.call_count == len(COUNTER_FLAG_NAMES)

        planned_counters = [counter for counter in UsageCounter if counter not in PLAN_DEFERRED_COUNTERS]
        assert report.counts == {
            **{key: [] for key in (*planned_counters, *SANDBOX_COMPUTE_RESOURCE_KEYS)},
            UsageCounter.CDP_INVOCATIONS.value: [(1, 12)],
            UsageCounter.WORKFLOW_EMAILS.value: [(1, 3)],
        }
        assert report.usage_sources == {
            **{counter.value.removeprefix("teams_with_"): "legacy" for counter in planned_counters},
            "cdp_billable_invocations_in_period": "both",
        }
        assert report.counter_comparisons == (
            None
            if fails
            else {
                "cdp_billable_invocations_in_period": UsageCounterComparisonRows(
                    legacy_by_team={1: 12}, realtime_by_team={} if empty else {1: {"org-a": 4}, 2: {"org-a": 5}}
                )
            }
        )
        records_query.assert_called_once_with(period, ("cdp_billable_invocations",), "usage_reports_v2")
        legacy_query.assert_called_once_with(period.start, period.end)
        email_query.assert_called_once_with(period.start, period.end)
        assert SHADOW_FAILURES.labels(caller="usage_reports_v2", stage="scan")._value.get() == failures_before + int(
            fails
        )
        with self.assertRaisesRegex(ValueError, "across periods"):
            service.fetch_report(
                DayRange(start=period.start + timedelta(days=1), end=period.end + timedelta(days=1)), plan=plan
            )

    @override_settings(USAGE_COUNTER_REALTIME_MODES="")
    def test_legacy_report_without_plan_does_not_query_records(self) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        self.records.side_effect = AssertionError("unexpected scan")
        self.legacy[UsageCounter.CDP_INVOCATIONS].return_value = [(1, 12)]
        with patch("posthoganalytics.get_feature_flag") as flag:
            report = UsageCounterService().fetch_report(period)
        assert report.counts[UsageCounter.CDP_INVOCATIONS.value] == [(1, 12)]
        assert report.usage_sources is None
        assert report.counter_comparisons is None
        self.records.assert_not_called()
        flag.assert_not_called()

    @parameterized.expand([("legacy",), ("both",)])
    def test_authoritative_query_failure_fails_report(self, mode: str) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        self.legacy[UsageCounter.CDP_INVOCATIONS].side_effect = RuntimeError("legacy unavailable")
        service = UsageCounterService()
        with (
            self.settings(USAGE_COUNTER_REALTIME_MODES=f"cdp-invocations:{mode}"),
            patch("posthoganalytics.get_feature_flag", return_value="legacy"),
        ):
            plan = service.resolve_plan(period, complete=True)
        with self.assertRaisesRegex(RuntimeError, "legacy unavailable"):
            service.fetch_report(period, plan=plan)

    @parameterized.expand(
        [
            ("cross_midnight", 25, UTC),
            ("offset_crosses_utc_midnight", 24, timezone(timedelta(hours=-5))),
            ("naive", 24, None),
            ("empty", 0, UTC),
        ]
    )
    def test_rejects_invalid_scan_windows(self, _name: str, hours: int, tz: timezone | None) -> None:
        start = datetime(2026, 5, 4, tzinfo=tz)
        with self.assertRaises(ValueError):
            validate_usage_record_window(DayRange(start=start, end=start + timedelta(hours=hours)))

    @parameterized.expand(
        [(None,), (False,), (True,), ("legacy",), ("both",), ("realtime",), ("invalid",), (RuntimeError("offline"),)]
    )
    @override_settings(USAGE_COUNTER_REALTIME_MODES="")
    def test_flag_selects_query_mode_or_defaults_to_legacy(self, flag_value: str | bool | None | Exception) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        records_query = self.records
        records_query.return_value = UsageRecordTotals(
            totals=[UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="workflow_emails_sent", quantity=9)]
        )
        self.legacy[UsageCounter.WORKFLOW_EMAILS].return_value = [(1, 12)]
        service = UsageCounterService()
        with patch(
            "posthoganalytics.get_feature_flag",
            side_effect=lambda name, distinct_id: flag_value if name.endswith("workflow-emails") else "legacy",
        ) as flag:
            if isinstance(flag_value, Exception):
                flag.side_effect = flag_value
            plan = service.resolve_plan(period, complete=True)
            report = service.fetch_report(period, plan=plan)
            assert report.counts[UsageCounter.WORKFLOW_EMAILS.value] == [(1, 9 if flag_value == "realtime" else 12)]
            assert plan.modes[UsageCounter.WORKFLOW_EMAILS] == (
                UsageCounterMode(flag_value) if flag_value in ("both", "realtime") else UsageCounterMode.LEGACY
            )
            assert (report.counter_comparisons is not None) == (flag_value in ("both", "realtime"))
            assert records_query.call_count == int(flag_value in ("both", "realtime"))
            assert flag.call_count == len(COUNTER_FLAG_NAMES)

    @parameterized.expand(
        [
            (
                "before the transactional email launch",
                datetime(2026, 5, 4, tzinfo=UTC),
                1,
                UsageCounterMode.REALTIME,
                9,
            ),
            ("from the transactional email launch", datetime(2026, 5, 4, tzinfo=UTC), 0, UsageCounterMode.BOTH, 12),
            (
                "from the launch in a window with an offset",
                datetime(2026, 5, 3, 20, tzinfo=timezone(timedelta(hours=-4))),
                0,
                UsageCounterMode.BOTH,
                12,
            ),
        ]
    )
    @override_settings(USAGE_COUNTER_REALTIME_MODES="workflow-emails:realtime")
    def test_realtime_email_counter_turns_shadow_from_the_transactional_email_launch(
        self, _name: str, start: datetime, launch_in_days: int, mode: UsageCounterMode, emails: int
    ) -> None:
        period = DayRange(start=start, end=start + timedelta(days=1))
        self.records.return_value = UsageRecordTotals(
            totals=[UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="workflow_emails_sent", quantity=9)]
        )
        self.legacy[UsageCounter.WORKFLOW_EMAILS].return_value = [(1, 12)]
        service = UsageCounterService()
        with (
            patch.object(
                usage_report,
                "TRANSACTIONAL_EMAIL_BILLING_START_DATE",
                date(2026, 5, 4) + timedelta(days=launch_in_days),
            ),
            patch("posthoganalytics.get_feature_flag", return_value="legacy"),
        ):
            plan = service.resolve_plan(period, complete=True)
            report = service.fetch_report(period, plan=plan)

        assert plan.modes[UsageCounter.WORKFLOW_EMAILS] == mode
        assert report.counts[UsageCounter.WORKFLOW_EMAILS.value] == [(1, emails)]

    @parameterized.expand([("both", True), ("realtime", True), ("legacy", False), ("unknown", False)])
    def test_local_override_does_not_consult_flag_service(self, mode: str, enabled: bool) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        service = UsageCounterService()
        with (
            self.settings(USAGE_COUNTER_REALTIME_MODES=f"cdp-invocations:{mode}"),
            patch("posthoganalytics.get_feature_flag") as flag,
        ):
            plan = service.resolve_plan(period, complete=True)
            assert (service.fetch_report(period, plan=plan).counter_comparisons is not None) == enabled
            assert all(call.args[0] != "usage-counter-realtime-cdp-invocations" for call in flag.call_args_list)

    @parameterized.expand(list(product(UsageCounterMode, (0, 1))))
    @time_machine.travel("2026-05-04T12:00:00Z", tick=False)
    def test_resolved_mode_selects_queries_for_every_day(self, mode: UsageCounterMode, days_ago: int) -> None:
        start = datetime(2026, 5, 4, tzinfo=UTC) - timedelta(days=days_ago)
        period = DayRange(start=start, end=start + timedelta(days=1))
        legacy = self.legacy[UsageCounter.WORKFLOW_EMAILS]
        legacy.return_value = [(1, 12)]
        records = self.records
        records.return_value = UsageRecordTotals(
            totals=[UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="workflow_emails_sent", quantity=9)]
        )
        service = UsageCounterService()
        plan = UsageCounterPlan(
            period=period,
            caller="usage_reports_v2",
            modes={**dict.fromkeys(UsageCounter, UsageCounterMode.LEGACY), UsageCounter.WORKFLOW_EMAILS: mode},
            complete=days_ago > 0,
        )
        report = service.fetch_report(period, plan=plan)
        assert set(report.counts) == {*UsageCounter, *SANDBOX_COMPUTE_RESOURCE_KEYS}
        assert report.counts[UsageCounter.WORKFLOW_EMAILS.value] == [
            (1, 9 if mode == UsageCounterMode.REALTIME else 12)
        ]
        compares = mode == UsageCounterMode.BOTH or (mode == UsageCounterMode.REALTIME and days_ago > 0)
        assert legacy.call_count == int(mode != UsageCounterMode.REALTIME or compares)
        assert records.call_count == int(mode != UsageCounterMode.LEGACY)
        assert report.counter_comparisons == (
            {
                "workflow_emails_sent_in_period": UsageCounterComparisonRows(
                    legacy_by_team={1: 12}, realtime_by_team={1: {"org-a": 9}}
                )
            }
            if compares
            else None
        )
        if mode == UsageCounterMode.REALTIME:
            records.side_effect = RuntimeError("records unavailable")
            with self.assertRaisesRegex(RuntimeError, "records unavailable"):
                service.fetch_report(period, plan=plan)

    @override_settings(USAGE_COUNTER_REALTIME_MODES="")
    def test_mode_cache_expires_without_changing_existing_plan(self) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        service = UsageCounterService()
        with (
            patch("posthog.usage_counters.time.monotonic", return_value=100) as clock,
            patch("posthoganalytics.get_feature_flag", return_value="both") as flag,
        ):
            modes = resolve_modes()
            assert modes == {
                counter: UsageCounterMode.BOTH if counter in COUNTER_FLAG_NAMES else UsageCounterMode.LEGACY
                for counter in UsageCounter
            }
            plan = service.resolve_plan(period, complete=True)
            flag.return_value = "realtime"
            assert resolve_modes() == modes
            assert flag.call_count == len(COUNTER_FLAG_NAMES)
            clock.return_value = 161
            assert resolve_modes() == {
                counter: UsageCounterMode.REALTIME if counter in COUNTER_FLAG_NAMES else UsageCounterMode.LEGACY
                for counter in UsageCounter
            }
            assert flag.call_count == 2 * len(COUNTER_FLAG_NAMES)
            with self.settings(USAGE_COUNTER_REALTIME_MODES="cdp-invocations:legacy"):
                assert resolve_modes()[UsageCounter.CDP_INVOCATIONS] == UsageCounterMode.LEGACY
            report = service.fetch_report(period, plan=plan)
            assert report.counts[UsageCounter.CDP_INVOCATIONS.value] == []
            assert report.counter_comparisons == {
                counter.value.removeprefix("teams_with_"): UsageCounterComparisonRows(
                    legacy_by_team={}, realtime_by_team={}
                )
                for counter in COUNTER_FLAG_NAMES
                if counter not in PLAN_DEFERRED_COUNTERS
            }

    @parameterized.expand([("success",), ("records",), ("legacy_comparison",)])
    def test_mixed_sources_share_one_scan_and_preserve_authoritative_failure(self, failure: str) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        cdp_legacy = self.legacy[UsageCounter.CDP_INVOCATIONS]
        cdp_legacy.return_value = [(1, 12)]
        email_legacy = self.legacy[UsageCounter.WORKFLOW_EMAILS]
        email_legacy.return_value = [(1, 5)]
        email_legacy.side_effect = RuntimeError("legacy unavailable") if failure == "legacy_comparison" else None
        records = self.records
        records.return_value = UsageRecordTotals(
            totals=[
                UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="cdp_billable_invocations", quantity=9),
                UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="workflow_emails_sent", quantity=3),
            ]
        )
        records.side_effect = RuntimeError("records unavailable") if failure == "records" else None
        service = UsageCounterService()
        plan = UsageCounterPlan(
            period=period,
            caller="usage_reports_v2",
            modes={
                UsageCounter.CDP_INVOCATIONS: UsageCounterMode.BOTH,
                UsageCounter.WORKFLOW_EMAILS: UsageCounterMode.REALTIME,
            },
            complete=True,
        )
        if failure == "records":
            with self.assertRaisesRegex(RuntimeError, "records unavailable"):
                service.fetch_report(period, plan=plan)
        else:
            report = service.fetch_report(period, plan=plan)
            assert report.counts[UsageCounter.CDP_INVOCATIONS.value] == [(1, 12)]
            assert report.counts[UsageCounter.WORKFLOW_EMAILS.value] == [(1, 3)]
            expected = {
                "cdp_billable_invocations_in_period": UsageCounterComparisonRows(
                    legacy_by_team={1: 12}, realtime_by_team={1: {"org-a": 9}}
                )
            }
            if failure != "legacy_comparison":
                expected["workflow_emails_sent_in_period"] = UsageCounterComparisonRows(
                    legacy_by_team={1: 5}, realtime_by_team={1: {"org-a": 3}}
                )
            assert report.counter_comparisons == expected
            assert report.usage_sources is not None
            assert report.usage_sources["workflow_emails_sent_in_period"] == UsageCounterMode.REALTIME
        records.assert_called_once_with(
            period, ("cdp_billable_invocations", "workflow_emails_sent"), "usage_reports_v2"
        )
        email_legacy.assert_called_once_with(period.start, period.end)

    @parameterized.expand(list(product(UsageCounterMode, ("flag", "override"))))
    def test_remaining_readers_preserve_counts_and_exception_breakdowns(
        self, mode: UsageCounterMode, source: str
    ) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        counter_keys = {
            UsageCounter.EVENTS: ("events", 101),
            UsageCounter.ENHANCED_PERSON_EVENTS: ("enhanced_person_events", 102),
            UsageCounter.RECORDINGS: ("session_replay_recordings", 103),
            UsageCounter.MOBILE_RECORDINGS: ("mobile_replay_recordings", 104),
            UsageCounter.MOBILE_BILLABLE_RECORDINGS: ("mobile_replay_recordings", 104),
            UsageCounter.SURVEY_RESPONSES: ("survey_responses", 105),
            UsageCounter.AI_EVENTS: ("ai_events", 106),
            UsageCounter.AI_OVERAGE_BYTES: ("ai_overage_bytes", 116),
            UsageCounter.EXCEPTIONS: ("exceptions", 107),
            UsageCounter.CDP_INVOCATIONS: ("cdp_billable_invocations", 111),
            UsageCounter.FEATURE_FLAG_REQUESTS: ("feature_flag_requests", 108),
            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS: ("feature_flag_local_evaluation_requests", 109),
            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_NOT_MODIFIED_REQUESTS: (
                "feature_flag_local_evaluation_not_modified_requests",
                115,
            ),
            UsageCounter.WORKFLOW_EMAILS: ("workflow_emails_sent", 112),
            UsageCounter.WORKFLOW_PUSH: ("workflow_push_sent", 113),
            UsageCounter.WORKFLOW_SMS: ("workflow_sms_sent", 114),
            UsageCounter.WORKFLOW_INVOCATIONS: ("workflow_billable_invocations", 110),
        }
        flag_counters = {
            UsageCounter.FEATURE_FLAG_REQUESTS,
            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS,
            UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_NOT_MODIFIED_REQUESTS,
        }
        for index, counter in enumerate(counter_keys):
            self.legacy[counter].return_value = [("1" if counter in flag_counters else 1, index + 1)]
        self.exceptions.side_effect = None
        self.exceptions.return_value = ({"web": [[1, 3]], "web_lite": [[1, 5]]}, [[1, 9]])
        self.records.return_value = UsageRecordTotals(
            totals=[
                UsageRecordTotal(team_id=1, organization_id="org-a", usage_key=key, quantity=quantity)
                for key, quantity in dict(counter_keys.values()).items()
            ]
        )
        with (
            self.settings(
                USAGE_COUNTER_REALTIME_MODES=(
                    ",".join(f"{COUNTER_FLAG_NAMES[counter]}:{mode}" for counter in counter_keys)
                    if source == "override"
                    else ""
                )
            ),
            patch("posthoganalytics.get_feature_flag", return_value=mode if source == "flag" else "legacy"),
            # Deferred counters read their record keys once they join plans, so check those keys here too.
            patch("posthog.usage_counters.PLAN_DEFERRED_COUNTERS", frozenset()),
        ):
            service = UsageCounterService()
            plan = service.resolve_plan(period, complete=True, counters=tuple(counter_keys))
        report = service.fetch_report(period, plan=plan)

        for index, (counter, (_, quantity)) in enumerate(counter_keys.items()):
            assert plan.modes[counter] == mode
            assert report.counts[counter] == [(1, quantity if mode == UsageCounterMode.REALTIME else index + 1)]
        assert report.counts["teams_with_web_exceptions_captured_in_period"] == [(1, 3)]
        assert report.counts["teams_with_js_lite_exceptions_captured_in_period"] == [(1, 5)]
        self.exceptions.assert_called_once_with(period.start, period.end)
        self.legacy[UsageCounter.CDP_INVOCATIONS].assert_called_once_with(period.start, period.end)
        if mode == UsageCounterMode.LEGACY:
            self.records.assert_not_called()
            assert report.counter_comparisons is None
        else:
            self.records.assert_called_once_with(period, tuple(dict(counter_keys.values())), "usage_reports_v2")
            assert report.counter_comparisons == {
                counter.value.removeprefix("teams_with_"): UsageCounterComparisonRows(
                    legacy_by_team={1: index + 1}, realtime_by_team={1: {"org-a": quantity}}
                )
                for index, (counter, (_, quantity)) in enumerate(counter_keys.items())
            }

    @override_settings(USAGE_COUNTER_REALTIME_MODES="mobile-recordings:legacy,mobile-billable-recordings:both")
    def test_mobile_replay_counters_select_modes_independently_with_one_record_key(self) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        self.legacy[UsageCounter.MOBILE_RECORDINGS].return_value = [(1, 5)]
        self.legacy[UsageCounter.MOBILE_BILLABLE_RECORDINGS].return_value = [(1, 3)]
        self.records.return_value = UsageRecordTotals(
            totals=[
                UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="mobile_replay_recordings", quantity=7)
            ]
        )
        with patch("posthoganalytics.get_feature_flag", return_value="legacy"):
            service = UsageCounterService()
            plan = service.resolve_plan(
                period,
                complete=True,
                counters=(UsageCounter.MOBILE_RECORDINGS, UsageCounter.MOBILE_BILLABLE_RECORDINGS),
            )
        report = service.fetch_report(period, plan=plan)

        assert report.counts == {
            UsageCounter.MOBILE_RECORDINGS: [(1, 5)],
            UsageCounter.MOBILE_BILLABLE_RECORDINGS: [(1, 3)],
        }
        assert report.counter_comparisons == {
            "mobile_billable_recording_count_in_period": UsageCounterComparisonRows(
                legacy_by_team={1: 3}, realtime_by_team={1: {"org-a": 7}}
            ),
        }
        assert report.usage_sources == {
            "mobile_recording_count_in_period": UsageCounterMode.LEGACY,
            "mobile_billable_recording_count_in_period": UsageCounterMode.BOTH,
        }
        self.records.assert_called_once_with(period, ("mobile_replay_recordings",), "usage_reports_v2")
        self.legacy[UsageCounter.MOBILE_BILLABLE_RECORDINGS].assert_called_once_with(period.start, period.end)

    @parameterized.expand([("daily_report", True), ("usage_reports_v2", True), ("quota_limiting", False)])
    def test_legacy_readers_preserve_caller_deduplication_and_exception_breakdowns(
        self, caller: UsageCounterCaller, is_report: bool
    ) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        self.legacy[UsageCounter.EVENTS].return_value = [(1, 7)]
        self.exceptions.side_effect = None
        self.exceptions.return_value = ({"web": [(1, 3)]}, [(1, 3)])
        plan = UsageCounterPlan(
            period=period,
            caller=caller,
            modes=dict.fromkeys((UsageCounter.EVENTS, UsageCounter.EXCEPTIONS), UsageCounterMode.LEGACY),
        )
        expected = {UsageCounter.EVENTS.value: [(1, 7)], UsageCounter.EXCEPTIONS.value: [(1, 3)]}
        if is_report:
            expected["teams_with_web_exceptions_captured_in_period"] = [(1, 3)]
        assert UsageCounterService().fetch_report(period, plan=plan).counts == expected
        self.events.assert_called_once_with(period.start, period.end, count_distinct=is_report)
        self.exceptions.assert_called_once_with(period.start, period.end)
        self.records.assert_not_called()

    @parameterized.expand([(False,), (True,)])
    def test_realtime_exceptions_keep_the_legacy_breakdown_for_a_partial_day(self, fails: bool) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        self.records.return_value = UsageRecordTotals(
            totals=[UsageRecordTotal(team_id=1, organization_id="org-a", usage_key="exceptions", quantity=7)]
        )
        with patch("posthoganalytics.get_feature_flag", return_value="realtime"):
            service = UsageCounterService()
            plan = service.resolve_plan(period, complete=False, counters=(UsageCounter.EXCEPTIONS,))
        assert plan.modes == {UsageCounter.EXCEPTIONS: UsageCounterMode.REALTIME}
        self.exceptions.side_effect = RuntimeError("legacy unavailable") if fails else None
        self.exceptions.return_value = ({"web": [(1, 3)]}, [(1, 3)])
        if fails:
            with self.assertRaisesRegex(RuntimeError, "legacy unavailable"):
                service.fetch_report(period, plan=plan)
        else:
            report = service.fetch_report(period, plan=plan)
            assert report.counts == {
                UsageCounter.EXCEPTIONS.value: [(1, 7)],
                "teams_with_web_exceptions_captured_in_period": [(1, 3)],
            }
            assert report.counter_comparisons == {
                "exceptions_captured_in_period": UsageCounterComparisonRows(
                    legacy_by_team={1: 3}, realtime_by_team={1: {"org-a": 7}}
                )
            }
            assert report.usage_sources == {"exceptions_captured_in_period": UsageCounterMode.REALTIME}
        self.exceptions.assert_called_once_with(period.start, period.end)

    @parameterized.expand([(mode,) for mode in UsageCounterMode])
    def test_legacy_only_counters_preserve_values_and_bundled_series(self, flag_mode: UsageCounterMode) -> None:
        period = DayRange(start=datetime(2026, 5, 4, tzinfo=UTC), end=datetime(2026, 5, 5, tzinfo=UTC))
        counters = (
            UsageCounter.ROWS_SYNCED,
            UsageCounter.FREE_HISTORICAL_ROWS_SYNCED,
            UsageCounter.ROWS_EXPORTED,
            UsageCounter.LOGS_BYTES,
            UsageCounter.LOGS_RETENTION_30D_BYTES,
            UsageCounter.LOGS_RETENTION_BYTE_DAYS,
            UsageCounter.AI_CREDITS,
            UsageCounter.SIGNALS_CREDITS,
            UsageCounter.SIGNALS_SPEND_CREDITS,
            UsageCounter.POSTHOG_CODE_CREDITS,
            UsageCounter.SANDBOX_COMPUTE_CREDITS,
            UsageCounter.REPLAY_VISION_CREDITS,
        )
        expected = {counter.value: [(1, index + 1)] for index, counter in enumerate(counters)}
        dictionary_readers = {
            UsageCounter.ROWS_SYNCED,
            UsageCounter.FREE_HISTORICAL_ROWS_SYNCED,
            UsageCounter.ROWS_EXPORTED,
        }
        for index, counter in enumerate(counters):
            self.legacy[counter].return_value = (
                [{"team_id": 1, "total": index + 1}] if counter in dictionary_readers else expected[counter]
            )
        self.logs_retention.side_effect = None
        self.logs_retention.return_value = {
            "14d": [(1, 17)],
            "30d": expected[UsageCounter.LOGS_RETENTION_30D_BYTES],
            "90d": [(2, 23)],
        }
        self.sandbox_compute.side_effect = None
        self.sandbox_compute.return_value = SandboxComputeUsageByTeam(
            credits=expected[UsageCounter.SANDBOX_COMPUTE_CREDITS],
            cpu_millicore_seconds=[(1, 29)],
            memory_mib_seconds=[(2, 31)],
            ai_credits=[(1, 37)],
        )
        expected.update(
            {
                "teams_with_logs_retention_14d_bytes_in_period": [(1, 17)],
                "teams_with_logs_retention_90d_bytes_in_period": [(2, 23)],
                "teams_with_sandbox_compute_cpu_millicore_seconds_in_period": [(1, 29)],
                "teams_with_sandbox_compute_memory_mib_seconds_in_period": [(2, 31)],
                "teams_with_ai_compute_credits_used_in_period": [(1, 37)],
            }
        )
        with patch("posthoganalytics.get_feature_flag", return_value=flag_mode) as flag:
            service = UsageCounterService()
            plan = service.resolve_plan(period, complete=True, counters=counters)
        report = service.fetch_report(period, plan=plan)

        assert plan.modes == dict.fromkeys(counters, UsageCounterMode.LEGACY)
        assert report.counts == expected
        assert report.usage_sources is None
        assert report.counter_comparisons is None
        assert {call.args[0] for call in flag.call_args_list} == {
            f"usage-counter-realtime-{suffix}" for suffix in COUNTER_FLAG_NAMES.values()
        }
        self.records.assert_not_called()
        self.logs_retention.assert_called_once_with(period.start, period.end)
        self.sandbox_compute.assert_called_once_with(period.start, period.end)
