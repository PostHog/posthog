"""
The feature flag rule of a rule-linked experiment against the rule saved at launch. Pure functions, no I/O.

The results count exposures by the flag key and the variants saved at launch, so they don't follow a later edit of the
rule. The users do: the flag service assigns them by the rule as it is now.
"""

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingActionKind,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.context import HealthContext, RuleSinceLaunch
from products.experiments.backend.health.skips import (
    FLAG_DELETED,
    NOT_AFTER_END,
    NOT_ON_ARCHIVED,
    RUNS_AFTER_LAUNCH,
    CheckOutcome,
    CheckValues,
    not_applicable,
    not_checked,
)
from products.experiments.backend.health.split_changes import describe_split, split_value
from products.feature_flags.backend.facade.edits import parse_variants, same_assignment

# pinned: the subcodes are sent as `finding_subcode` on the health finding events, so insights group on them.
RULE_REMOVED = "rule_removed"
FLAG_RENAMED = "flag_renamed"
SPLIT_CHANGED = "split_changed"


def rule_changed_since_launch_values(ctx: HealthContext) -> CheckValues:
    rule = ctx.rule_since_launch
    if rule is None:
        return {}
    return {
        ExperimentHealthValueKey.FLAG_KEY_AT_LAUNCH: rule.at_launch.flag_key or rule.flag_key,
        ExperimentHealthValueKey.FLAG_KEY: rule.flag_key,
        ExperimentHealthValueKey.RULE_SPLIT_AT_LAUNCH: split_value(parse_variants(rule.at_launch.variants)),
        ExperimentHealthValueKey.RULE_SPLIT: None
        if rule.now is None
        else split_value(parse_variants(rule.now.variants)),
    }


def rule_changed_since_launch(ctx: HealthContext) -> CheckOutcome:
    if ctx.archived:
        return not_applicable(NOT_ON_ARCHIVED)
    if not ctx.is_launched:
        return not_applicable(RUNS_AFTER_LAUNCH)
    # After the end the flag often holds the shipped decision, not the setup of the run.
    if ctx.has_ended:
        return not_applicable(NOT_AFTER_END)
    rule = ctx.rule_since_launch
    if rule is None:
        return not_checked("Couldn't check because the rule saved at launch can't be read")
    if rule.flag_deleted:
        return not_applicable(FLAG_DELETED)
    key_at_launch = rule.at_launch.flag_key or rule.flag_key
    if rule.now is None:
        return _finding(
            subcode=RULE_REMOVED,
            title="The experiment's feature flag rule was removed after launch",
            detail=(
                f'The feature flag "{rule.flag_key}" no longer has the experiment rule that this experiment runs on, '
                "so no user gets its variants and the experiment counts no new exposures. A rule added to the flag "
                "now is a new rule that this experiment isn't linked to. End the experiment to keep the results from "
                "before the removal."
            ),
            evidence={"flag_key": rule.flag_key},
            actions=(ExperimentHealthFindingActionKind.END_EXPERIMENT,),
        )
    if rule.flag_key != key_at_launch:
        return _finding(
            subcode=FLAG_RENAMED,
            title="The feature flag was renamed after launch",
            detail=(
                f'The experiment counts the exposures of the feature flag "{key_at_launch}", its key at launch. The '
                f'flag is now "{rule.flag_key}", so the exposures that it sends don\'t count. Rename the flag back to '
                f'"{key_at_launch}".'
            ),
            evidence={"flag_key_at_launch": key_at_launch, "flag_key": rule.flag_key},
        )
    return _split_changed(rule, rule.now.variants)


def _split_changed(rule: RuleSinceLaunch, variants_now: list[dict]) -> ExperimentHealthFinding | None:
    at_launch, now = parse_variants(rule.at_launch.variants), parse_variants(variants_now)
    if same_assignment(at_launch, now):
        return None
    return _finding(
        subcode=SPLIT_CHANGED,
        title="The variant split of the experiment's rule changed after launch",
        detail=(
            f"The rule's split changed from {describe_split(at_launch)} to {describe_split(now)}. Users who were "
            "already exposed can get another variant, which mixes their behavior across variants and biases the "
            f"results. Set the split of the rule back to {describe_split(at_launch)}."
        ),
        evidence={"split_at_launch": describe_split(at_launch), "split": describe_split(now)},
    )


def _finding(
    *,
    subcode: str,
    title: str,
    detail: str,
    evidence: dict[str, str],
    actions: tuple[ExperimentHealthFindingActionKind, ...] = (ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG,),
) -> ExperimentHealthFinding:
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.RULE_CHANGED_SINCE_LAUNCH,
        subcode=subcode,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=actions,
        diagnostic_ref=None,
    )
