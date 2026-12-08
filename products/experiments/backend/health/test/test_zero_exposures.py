from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import time_machine
from posthog.test.base import BaseTest
from unittest import TestCase

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import MultipleVariantHandling

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingActionKind,
    ExperimentHealthFindingSeverity,
)
from products.experiments.backend.health.checks.exposure_criteria import EXPOSURE_EVENT_NOT_INGESTED
from products.experiments.backend.health.checks.zero_exposures import (
    CALLS_NOT_COUNTED,
    CUSTOM_EXPOSURE_NOT_MATCHED,
    EXPERIMENT_PAUSED,
    FLAG_NOT_CALLED,
    FLAG_OFF,
    REPORTED_BY_RULE_CHANGES,
    RULE_ASSIGNS_NO_VARIANT,
    RULE_NOT_MATCHED,
    RULE_PAUSED,
    SDK_WITHOUT_RULE_SUPPORT,
    TEST_ACCOUNT_FILTER,
    reads_flag_calls_by_library,
    zero_exposures,
)
from products.experiments.backend.health.context import (
    ExposureEvents,
    ExposureTotals,
    FlagState,
    HealthContext,
    LibraryFlagCalls,
    RuleSinceLaunch,
    load_health_context,
)
from products.experiments.backend.health.skips import CheckSkip, not_applicable
from products.experiments.backend.health.test.factories import ENDED, EVENTS_LIMITED, RUNNING_CONTEXT
from products.experiments.backend.models.experiment import Experiment
from products.feature_flags.backend.facade.edits import FlagVariant
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.rules import ExperimentRuleConfig
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig

Action = ExperimentHealthFindingActionKind
WARNING = ExperimentHealthFindingSeverity.WARNING
INFO = ExperimentHealthFindingSeverity.INFO

FLAG = FlagState(
    active=True,
    deleted=False,
    release_groups=(),
    variants=(FlagVariant(key="control", rollout_percentage=50), FlagVariant(key="test", rollout_percentage=50)),
    reachable_conditions=(),
)
NO_EXPOSURES = ExposureTotals(
    total_exposures={"control": 0, "test": 0},
    multiple_variant_handling=MultipleVariantHandling.EXCLUDE,
    sample_ratio_mismatch_p_value=None,
    sample_ratio_expected={},
    daily_exposures={},
    hours_since_launch=48,
    counts_groups=False,
    filters_test_accounts=True,
    has_positive_test_account_filter=False,
)
TEST_ACCOUNTS_ONLY = replace(NO_EXPOSURES, exposed_without_test_account_filter=12)
FLAG_CALLS = ExposureEvents(
    custom_event=None, required_flag_key="checkout-test", variant_property="$feature_flag_response", flag_key_filters=()
)
CUSTOM_EVENT = ExposureEvents(
    custom_event="checkout_viewed",
    required_flag_key=None,
    variant_property="$feature/checkout-test",
    flag_key_filters=(),
)
ACTION = replace(CUSTOM_EVENT, custom_event=None)

RULE = ExperimentRuleConfig(
    variants=[{"key": "control", "rollout_percentage": 50}, {"key": "test", "rollout_percentage": 50}],
    rollout_percentage=100,
    assign_variant_by=None,
    holdout=None,
    rule_id="11111111-1111-4111-8111-111111111111",
    flag_key="checkout-test",
)
PAUSED_RULE = replace(RULE, paused=True)
OLD_SDK_CALLS = LibraryFlagCalls(
    library="posthog-ios",
    version="3.2.0",
    calls=900,
    calls_reading_rules=0,
    rule_calls=0,
    rule_paused_calls=0,
    rule_calls_without_variant=0,
)
OLD_WEB_CALLS = replace(OLD_SDK_CALLS, library="web", version="1.180.0", calls=300)
RULE_SDK_CALLS = LibraryFlagCalls(
    library="posthog-python",
    version="7.87.0",
    calls=50,
    calls_reading_rules=50,
    rule_calls=50,
    rule_paused_calls=0,
    rule_calls_without_variant=0,
)
OTHER_RULE_CALLS = replace(RULE_SDK_CALLS, rule_calls=0)
PAUSED_RULE_CALLS = replace(RULE_SDK_CALLS, rule_paused_calls=50, rule_calls_without_variant=50)
HELD_OUT_CALLS = replace(RULE_SDK_CALLS, rule_calls_without_variant=50)

LAUNCHED_AT = datetime(2026, 10, 1, tzinfo=UTC)
ENDED_AT = datetime(2026, 10, 10, tzinfo=UTC)
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


class TestZeroExposures(TestCase):
    @parameterized.expand(
        [
            (
                "flag_not_called",
                {"flag_called_during_run": False},
                FLAG_NOT_CALLED,
                (Action.SHOW_SETUP_CODE,),
                WARNING,
            ),
            (
                "flag_called",
                {"flag_called_during_run": True},
                CALLS_NOT_COUNTED,
                (Action.OPEN_FEATURE_FLAG, Action.EDIT_EXPOSURE_CRITERIA),
                WARNING,
            ),
            (
                "flag_called_by_test_accounts_only",
                {"flag_called_during_run": True, "exposures": TEST_ACCOUNTS_ONLY},
                CALLS_NOT_COUNTED,
                (Action.EDIT_EXPOSURE_CRITERIA, Action.OPEN_FEATURE_FLAG),
                WARNING,
            ),
            ("calls_unknown", {"flag_called_during_run": None}, None, (Action.EDIT_EXPOSURE_CRITERIA,), WARNING),
            ("paused", {"is_paused": True, "flag_called_during_run": True}, EXPERIMENT_PAUSED, (), INFO),
            (
                "paused_flag_not_called",
                {"is_paused": True, "flag_called_during_run": False},
                FLAG_NOT_CALLED,
                (Action.SHOW_SETUP_CODE,),
                WARNING,
            ),
            (
                "paused_custom_event",
                {"is_paused": True, "exposure_events": CUSTOM_EVENT, "flag_called_during_run": False},
                EXPERIMENT_PAUSED,
                (),
                INFO,
            ),
            (
                "custom_event_whatever_the_flag_calls",
                {"exposure_events": CUSTOM_EVENT, "flag_called_during_run": False},
                CUSTOM_EXPOSURE_NOT_MATCHED,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "action",
                {"exposure_events": ACTION, "flag_called_during_run": False},
                CUSTOM_EXPOSURE_NOT_MATCHED,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "unreadable_criteria",
                {"exposure_events": None, "flag_called_during_run": False},
                None,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "deleted_flag",
                {"flag": replace(FLAG, deleted=True), "flag_called_during_run": False},
                None,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "billing_limit_after_calls_during_the_run",
                {"billing_limits": EVENTS_LIMITED, "flag_called_during_run": True},
                CALLS_NOT_COUNTED,
                (Action.OPEN_FEATURE_FLAG, Action.EDIT_EXPOSURE_CRITERIA),
                WARNING,
            ),
            ("ended_flag_not_called", {**ENDED, "flag_called_during_run": False}, FLAG_NOT_CALLED, (), INFO),
            (
                "ended_flag_called",
                {**ENDED, "flag_called_during_run": True},
                CALLS_NOT_COUNTED,
                (Action.OPEN_FEATURE_FLAG, Action.EDIT_EXPOSURE_CRITERIA),
                WARNING,
            ),
            (
                "ended_flag_called_by_test_accounts_only",
                {**ENDED, "flag_called_during_run": True, "exposures": TEST_ACCOUNTS_ONLY},
                CALLS_NOT_COUNTED,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "ended_calls_unknown",
                {**ENDED, "flag_called_during_run": None},
                None,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                INFO,
            ),
            (
                "ended_custom_event",
                {**ENDED, "exposure_events": CUSTOM_EVENT, "flag_called_during_run": False},
                CUSTOM_EXPOSURE_NOT_MATCHED,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
            (
                "ended_custom_event_never_received",
                {**ENDED, "exposure_events": CUSTOM_EVENT, "events_received": {"checkout_viewed": False}},
                EXPOSURE_EVENT_NOT_INGESTED,
                (Action.EDIT_EXPOSURE_CRITERIA,),
                WARNING,
            ),
        ]
    )
    def test_names_the_cause(
        self,
        _name: str,
        changes: dict[str, Any],
        subcode: str | None,
        actions: tuple[Action, ...],
        severity: ExperimentHealthFindingSeverity,
    ) -> None:
        ctx = replace(
            RUNNING_CONTEXT, **{"flag": FLAG, "exposures": NO_EXPOSURES, "exposure_events": FLAG_CALLS, **changes}
        )

        finding = zero_exposures(ctx)

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual((finding.subcode, finding.actions, finding.severity), (subcode, actions, severity))
        self.assertEqual(finding.detail.startswith("No users were exposed while the experiment ran"), ctx.has_ended)
        self.assertEqual(
            finding.detail.endswith("resuming it exposes nobody until your code reads the flag."),
            ctx.is_paused and subcode == FLAG_NOT_CALLED,
        )

    @parameterized.expand(
        [
            ("old_sdks_call_the_flag", {}, SDK_WITHOUT_RULE_SUPPORT, True),
            (
                "another_rule_answers_the_rule_sdks",
                {"calls": (OLD_SDK_CALLS, OTHER_RULE_CALLS)},
                RULE_NOT_MATCHED,
                True,
            ),
            (
                "rule_rolled_out_to_nobody",
                {"calls": (OTHER_RULE_CALLS,), "rule_now": replace(RULE, rollout_percentage=0)},
                RULE_NOT_MATCHED,
                True,
            ),
            ("rule_paused", {"rule_now": PAUSED_RULE}, RULE_PAUSED, False),
            (
                "rule_paused_and_not_called",
                {"rule_now": PAUSED_RULE, "flag_called_during_run": False},
                FLAG_NOT_CALLED,
                False,
            ),
            ("rule_resumed_after_paused_calls", {"calls": (PAUSED_RULE_CALLS,)}, None, True),
            ("rule_paused_until_the_end", {**ENDED, "calls": (PAUSED_RULE_CALLS,)}, RULE_PAUSED, True),
            ("rule_paused_after_the_end", {**ENDED, "rule_now": PAUSED_RULE}, SDK_WITHOUT_RULE_SUPPORT, True),
            ("rule_holds_everyone_out", {"calls": (HELD_OUT_CALLS,)}, RULE_ASSIGNS_NO_VARIANT, True),
            ("rule_answers_calls", {"calls": (RULE_SDK_CALLS,)}, CALLS_NOT_COUNTED, True),
            (
                "rule_answers_test_accounts",
                {"calls": (RULE_SDK_CALLS,), "exposed_without_filter": 12},
                CALLS_NOT_COUNTED,
                True,
            ),
            ("flag_not_called", {"flag_called_during_run": False}, FLAG_NOT_CALLED, False),
            ("flag_off", {"is_paused": True}, FLAG_OFF, False),
            ("flag_off_and_not_called", {"is_paused": True, "flag_called_during_run": False}, FLAG_NOT_CALLED, False),
            ("flag_deleted", {"flag_deleted": True}, None, False),
            ("calls_not_loaded", {"calls": None}, None, True),
            (
                "calls_not_readable",
                {"calls": None, "can_read_flag_calls": False, "flag_called_during_run": None},
                None,
                False,
            ),
            ("rule_removed", {"rule_now": None}, not_applicable(REPORTED_BY_RULE_CHANGES), False),
            ("rule_removed_after_end", {**ENDED, "rule_now": None}, None, False),
        ]
    )
    def test_names_the_cause_on_a_flag_rule(
        self, _name: str, changes: dict[str, Any], expected: str | CheckSkip | None, reads_calls: bool
    ) -> None:
        ctx_changes = dict(changes)
        calls = ctx_changes.pop("calls", (OLD_SDK_CALLS, OLD_WEB_CALLS))
        exposures = replace(
            NO_EXPOSURES,
            flag_calls_by_library=calls,
            exposed_without_test_account_filter=ctx_changes.pop("exposed_without_filter", 0),
        )
        rule = RuleSinceLaunch(
            at_launch=RULE,
            now=ctx_changes.pop("rule_now", RULE),
            flag_key="checkout-test",
            flag_deleted=ctx_changes.pop("flag_deleted", False),
            history_readable=True,
        )
        ctx = replace(
            RUNNING_CONTEXT,
            exposures=exposures,
            exposure_events=FLAG_CALLS,
            on_flag_rule=True,
            rule_since_launch=rule,
            **{"flag_called_during_run": True, **ctx_changes},
        )

        outcome = zero_exposures(ctx)

        unloaded = replace(ctx, exposures=replace(exposures, flag_calls_by_library=None))
        self.assertEqual(reads_flag_calls_by_library(unloaded), reads_calls)
        if isinstance(expected, CheckSkip):
            self.assertEqual(outcome, expected)
            return
        assert isinstance(outcome, ExperimentHealthFinding), outcome
        self.assertEqual(outcome.subcode, expected)
        self.assertEqual(outcome.reason, TEST_ACCOUNT_FILTER if "exposed_without_filter" in changes else None)
        if expected == SDK_WITHOUT_RULE_SUPPORT:
            self.assertEqual(outcome.evidence["libraries"], "posthog-ios 3.2.0, posthog-js 1.180.0")
            self.assertEqual(outcome.actions, () if ctx.has_ended else (Action.SHOW_SETUP_CODE,))
        if outcome.reason == TEST_ACCOUNT_FILTER:
            self.assertIn("the experiment's rule may target only your team", outcome.detail)
        if expected == RULE_NOT_MATCHED:
            self.assertEqual(
                "rollout of 0%" in outcome.title, rule.now is not None and rule.now.rollout_percentage == 0
            )
            self.assertEqual("such as posthog-ios 3.2.0." in outcome.detail, OLD_SDK_CALLS in calls)

    @parameterized.expand(
        [
            ("users", False, None, "No users exposed, although the feature flag is called", False, False),
            ("groups", True, None, "No groups exposed, although the feature flag is called", True, False),
            ("activation", False, "signed_up", "No users exposed, although the feature flag is called", False, True),
        ]
    )
    def test_names_what_a_call_needs_to_count(
        self,
        _name: str,
        counts_groups: bool,
        activation: str | None,
        title: str,
        names_the_group: bool,
        names_the_activation: bool,
    ) -> None:
        ctx = replace(
            RUNNING_CONTEXT,
            flag=FLAG,
            exposures=replace(NO_EXPOSURES, counts_groups=counts_groups),
            exposure_events=replace(FLAG_CALLS, activation=activation),
            flag_called_during_run=True,
        )

        finding = zero_exposures(ctx)

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual(
            (
                finding.title,
                "A call counts only when it carries the group" in finding.detail,
                'With the activation "signed_up" set' in finding.detail,
            ),
            (title, names_the_group, names_the_activation),
        )

    @parameterized.expand(
        [
            (
                "running",
                RUNNING_CONTEXT,
                1200,
                "test_account_filter",
                {"exposed_without_test_account_filter": 1200},
                "No users exposed: the test account filter removes all of them",
                "The exposure criteria filter out test accounts, and the project's test account filters match all 1,200 "
                'users that got a variant of the feature flag "checkout-test" during the experiment, so nobody is '
                "counted as exposed. If these are your own team's users, the experiment hasn't reached other users "
                "yet. The code that reads the flag may only run in development, or the release conditions may include "
                "only your team. Otherwise change the project's test account filters so "
                'that they don\'t match your users, or turn off "Filter out internal and test users" in the exposure '
                "criteria.",
            ),
            (
                "ended_one_user",
                replace(RUNNING_CONTEXT, **ENDED),
                1,
                "test_account_filter",
                {"exposed_without_test_account_filter": 1},
                "No users exposed: the test account filter removed all of them",
                "No users were exposed while the experiment ran, because the exposure criteria filter out test "
                "accounts, and the project's test account filters matched the only user that got a variant of the "
                "feature flag \"checkout-test\". If these were your own team's users, the experiment didn't reach "
                'other users. Otherwise turn off "Filter out internal and test users" in the exposure criteria to '
                "count them.",
            ),
            (
                "nobody_without_the_filter",
                RUNNING_CONTEXT,
                0,
                None,
                {"exposed_without_test_account_filter": 0},
                "No users exposed, although the feature flag is called",
                'PostHog has recorded calls of the feature flag "checkout-test" during the experiment, but none of them '
                "counts as an exposure. A call counts when the flag returns one of the experiment's variants and the "
                "user passes the exposure criteria. Check that the flag's release conditions include your users, and "
                "that the exposure criteria, such as the test account filter, don't leave them out.",
            ),
        ]
    )
    def test_counts_the_users_that_the_test_account_filter_removes(
        self,
        _name: str,
        base: HealthContext,
        exposed: int,
        reason: str | None,
        evidence: dict[str, int | str],
        title: str,
        detail: str,
    ) -> None:
        ctx = replace(
            base,
            flag=FLAG,
            exposures=replace(NO_EXPOSURES, exposed_without_test_account_filter=exposed),
            exposure_events=FLAG_CALLS,
            flag_called_during_run=True,
        )

        finding = zero_exposures(ctx)

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual(
            (finding.subcode, finding.reason, finding.title, finding.detail, finding.evidence),
            (CALLS_NOT_COUNTED, reason, title, detail, {"hours_since_launch": 48, **evidence}),
        )


class TestExposureActivation(BaseTest):
    @parameterized.expand(
        [
            (
                "event",
                {"kind": "ExperimentEventExposureConfig", "event": "signed_up", "properties": []},
                None,
                "signed_up",
            ),
            ("action", {"kind": "ActionsNode", "id": 7, "name": "Signed up"}, None, "Signed up"),
            (
                "ignored_next_to_a_custom_exposure_event",
                {"kind": "ExperimentEventExposureConfig", "event": "signed_up", "properties": []},
                {"kind": "ExperimentEventExposureConfig", "event": "checkout_viewed", "properties": []},
                None,
            ),
        ]
    )
    def test_reads_the_activation_the_exposure_query_applies(
        self, _name: str, activation: dict[str, Any], exposure: dict[str, Any] | None, expected: str | None
    ) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="checkout-test", created_by=self.user)
        criteria: dict[str, Any] = {"activation_config": activation}
        if exposure is not None:
            criteria["exposure_config"] = exposure
        experiment = Experiment.objects.create(
            team=self.team, name="exp", feature_flag=flag, start_date=LAUNCHED_AT, exposure_criteria=criteria
        )

        events = load_health_context(experiment).exposure_events

        assert events is not None
        self.assertEqual(events.activation, expected)


class TestFlagCalledDuringRun(BaseTest):
    @parameterized.expand(
        [
            ("never_called", LAUNCHED_AT, None, None, FlagEvaluationsMode.EVENTS, False, None),
            (
                "called_after_launch",
                LAUNCHED_AT,
                None,
                datetime(2026, 10, 2, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                True,
                None,
            ),
            (
                "called_before_launch_only",
                LAUNCHED_AT,
                None,
                datetime(2026, 9, 1, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                False,
                None,
            ),
            (
                "called_before_launch_with_calls_kept_out_of_events",
                LAUNCHED_AT,
                None,
                datetime(2026, 9, 1, tzinfo=UTC),
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                None,
                None,
            ),
            (
                "ended_called_during_the_run",
                LAUNCHED_AT,
                ENDED_AT,
                datetime(2026, 10, 5, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                True,
                False,
            ),
            (
                "ended_called_after_the_end_but_not_lately",
                LAUNCHED_AT,
                ENDED_AT,
                datetime(2026, 10, 15, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                None,
                False,
            ),
            (
                "ended_called_lately",
                LAUNCHED_AT,
                ENDED_AT,
                datetime(2026, 10, 19, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                None,
                True,
            ),
            ("ended_never_called", LAUNCHED_AT, ENDED_AT, None, FlagEvaluationsMode.EVENTS, False, False),
            (
                "ended_called_during_the_run_with_calls_kept_out_of_events",
                LAUNCHED_AT,
                ENDED_AT,
                datetime(2026, 10, 5, tzinfo=UTC),
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                True,
                None,
            ),
            (
                "ended_inside_the_quiet_period",
                LAUNCHED_AT,
                NOW - timedelta(days=3, minutes=59),
                datetime(2026, 10, 5, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                True,
                None,
            ),
            (
                "ended_past_the_quiet_period",
                LAUNCHED_AT,
                NOW - timedelta(days=3, minutes=61),
                datetime(2026, 10, 5, tzinfo=UTC),
                FlagEvaluationsMode.EVENTS,
                True,
                False,
            ),
            ("draft", None, None, None, FlagEvaluationsMode.EVENTS, None, None),
        ]
    )
    def test_reads_the_calls_during_and_after_the_run(
        self,
        _name: str,
        start_date: datetime | None,
        end_date: datetime | None,
        last_called_at: datetime | None,
        mode: FlagEvaluationsMode,
        during_run: bool | None,
        after_end: bool | None,
    ) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="checkout-test",
            created_by=self.user,
            last_called_at=last_called_at,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ]
                },
            },
        )
        experiment = Experiment.objects.create(
            team=self.team, name="exp", feature_flag=flag, start_date=start_date, end_date=end_date
        )

        with override_settings(FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE="events"), time_machine.travel(NOW, tick=False):
            ctx = load_health_context(experiment, can_read_flag_calls=True)

        self.assertEqual((ctx.flag_called_during_run, ctx.flag_called_after_end), (during_run, after_end))
