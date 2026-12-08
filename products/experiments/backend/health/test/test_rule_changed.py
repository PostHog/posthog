from dataclasses import replace
from typing import Any

from unittest import TestCase

from parameterized import parameterized

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthValueKey as Key,
)
from products.experiments.backend.health.checks.rule_changed import (
    ASSIGNMENT_RESET,
    FLAG_RENAMED,
    RULE_REMOVED,
    RULE_TYPE_CHANGED,
    SPLIT_CHANGED,
    rule_changed_since_launch,
    rule_changed_since_launch_values,
)
from products.experiments.backend.health.context import HealthContext, RuleGone, RuleSinceLaunch
from products.experiments.backend.health.skips import (
    FLAG_DELETED,
    NOT_AFTER_END,
    RUNS_AFTER_LAUNCH,
    CheckSkip,
    not_applicable,
    not_checked,
)
from products.experiments.backend.health.test.factories import DRAFT, ENDED, RUNNING, RUNNING_CONTEXT, Status
from products.feature_flags.backend.facade.rules import ExperimentRuleConfig, HoldoutRef

EVEN = [{"key": "control", "rollout_percentage": 50}, {"key": "test", "rollout_percentage": 50}]


def _rule(
    variants: list[dict[str, Any]] = EVEN, rollout: float = 100, holdout: float | None = None
) -> ExperimentRuleConfig:
    return ExperimentRuleConfig(
        variants=variants,
        rollout_percentage=rollout,
        assign_variant_by=None,
        holdout=None if holdout is None else HoldoutRef(id=None, exclusion_percentage=holdout),
        rule_id="r",
        flag_key="flag",
    )


UNCHANGED = _rule()


def _context(
    status: Status = RUNNING,
    *,
    now: ExperimentRuleConfig | None = UNCHANGED,
    flag_key: str = "flag",
    flag_deleted: bool = False,
    readable: bool = True,
    history_readable: bool = True,
    gone: RuleGone = "removed",
    assignment_kept: bool = True,
) -> HealthContext:
    rule = RuleSinceLaunch(
        at_launch=_rule(),
        now=now,
        flag_key=flag_key,
        flag_deleted=flag_deleted,
        history_readable=history_readable,
        gone=gone,
        assignment_kept=assignment_kept,
    )
    return replace(RUNNING_CONTEXT, **status, on_flag_rule=True, rule_since_launch=rule if readable else None)


class TestRuleChangedSinceLaunch(TestCase):
    @parameterized.expand(
        [
            ("unchanged", _context(), None),
            ("rollout_changed_only", _context(now=_rule(rollout=20)), None),
            ("rule_removed", _context(now=None), RULE_REMOVED),
            ("rule_type_changed", _context(now=None, gone="retyped"), RULE_TYPE_CHANGED),
            (
                "rule_unreadable_now",
                _context(now=None, gone="unreadable"),
                not_checked("Couldn't check because the experiment's feature flag rule can't be read"),
            ),
            ("flag_renamed", _context(flag_key="renamed"), FLAG_RENAMED),
            ("assignment_reset", _context(assignment_kept=False), ASSIGNMENT_RESET),
            ("removed_without_history_access", _context(now=None, history_readable=False), RULE_REMOVED),
            (
                "renamed_without_history_access",
                _context(flag_key="renamed", history_readable=False),
                not_checked("Couldn't check because you can't view the linked feature flag's history"),
            ),
            (
                "weights_changed",
                _context(
                    now=_rule([{"key": "control", "rollout_percentage": 30}, {"key": "test", "rollout_percentage": 70}])
                ),
                SPLIT_CHANGED,
            ),
            (
                "variant_added",
                _context(
                    now=_rule(
                        [*EVEN[:1], {"key": "test", "rollout_percentage": 25}, {"key": "new", "rollout_percentage": 25}]
                    )
                ),
                SPLIT_CHANGED,
            ),
            ("draft", _context(DRAFT), not_applicable(RUNS_AFTER_LAUNCH)),
            ("ended", _context(ENDED, now=None), not_applicable(NOT_AFTER_END)),
            ("flag_deleted", _context(now=None, flag_deleted=True), not_applicable(FLAG_DELETED)),
            (
                "rule_at_launch_unreadable",
                _context(readable=False),
                not_checked("Couldn't check because the rule saved at launch can't be read"),
            ),
        ]
    )
    def test_outcome(self, _name: str, ctx: HealthContext, expected: str | CheckSkip | None) -> None:
        outcome = rule_changed_since_launch(ctx)

        if isinstance(expected, str):
            assert isinstance(outcome, ExperimentHealthFinding), outcome
            self.assertEqual(outcome.subcode, expected)
        else:
            self.assertEqual(outcome, expected)

    @parameterized.expand(
        [
            (
                "renamed_with_a_new_split_rollout_and_holdout",
                _context(
                    flag_key="renamed",
                    now=_rule([{"key": "control", "rollout_percentage": 100}], rollout=20, holdout=10),
                ),
                {
                    Key.FLAG_KEY_AT_LAUNCH: "flag",
                    Key.FLAG_KEY: "renamed",
                    Key.RULE_SPLIT_AT_LAUNCH: "control 50% / test 50%",
                    Key.RULE_SPLIT: "control 100%",
                    Key.RULE_ROLLOUT_AT_LAUNCH_PERCENTAGE: 100,
                    Key.RULE_ROLLOUT_PERCENTAGE: 20,
                    Key.RULE_HOLDOUT_AT_LAUNCH_PERCENTAGE: None,
                    Key.RULE_HOLDOUT_PERCENTAGE: 10,
                },
            ),
            (
                "rule_removed",
                _context(now=None),
                {
                    Key.FLAG_KEY_AT_LAUNCH: "flag",
                    Key.FLAG_KEY: "flag",
                    Key.RULE_SPLIT_AT_LAUNCH: "control 50% / test 50%",
                    Key.RULE_SPLIT: None,
                    Key.RULE_ROLLOUT_AT_LAUNCH_PERCENTAGE: 100,
                    Key.RULE_HOLDOUT_AT_LAUNCH_PERCENTAGE: None,
                },
            ),
            (
                "without_history_access",
                _context(flag_key="renamed", history_readable=False),
                {
                    Key.FLAG_KEY: "renamed",
                    Key.RULE_SPLIT: "control 50% / test 50%",
                    Key.RULE_ROLLOUT_PERCENTAGE: 100,
                    Key.RULE_HOLDOUT_PERCENTAGE: None,
                },
            ),
            ("rule_at_launch_unreadable", _context(readable=False), {}),
        ]
    )
    def test_values(self, _name: str, ctx: HealthContext, expected: dict[Key, str | float | None]) -> None:
        self.assertEqual(rule_changed_since_launch_values(ctx), expected)
