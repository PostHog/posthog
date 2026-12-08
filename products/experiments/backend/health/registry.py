from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import assert_never

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.experiments.backend.facade.contracts import (
    ExperimentHealth,
    ExperimentHealthCheckKey,
    ExperimentHealthCheckResult,
    ExperimentHealthCheckRule,
    ExperimentHealthCheckStatus,
    ExperimentHealthFinding,
    ExperimentHealthRuleMinimum,
    ExperimentHealthRuleSide,
    ExperimentHealthRuleTest,
    ExperimentHealthValueKey,
)
from products.experiments.backend.facade.daily_calculation import DAILY_CALCULATION_DAYS
from products.experiments.backend.health.as_of import earliest_data_end, recorded_inputs, recording
from products.experiments.backend.health.checks.bias_risk import (
    MULTIPLE_VARIANT_BIAS_MINIMUM_COUNT,
    MULTIPLE_VARIANT_BIAS_THRESHOLD,
    bias_risk_multiple_excluded,
    bias_risk_values,
)
from products.experiments.backend.health.checks.billing_limit import (
    events_billing_limit,
    events_billing_limit_values,
    feature_flags_billing_limit,
    feature_flags_billing_limit_values,
)
from products.experiments.backend.health.checks.bucketing_changed import (
    bucketing_changed_mid_run,
    bucketing_changed_rows,
    bucketing_changed_values,
)
from products.experiments.backend.health.checks.conditions_changed import (
    release_conditions_changed_mid_run,
    release_conditions_changed_rows,
    release_conditions_changed_values,
)
from products.experiments.backend.health.checks.early_significance import (
    early_significance,
    early_significance_rows,
    early_significance_values,
)
from products.experiments.backend.health.checks.exposure_criteria import (
    exposure_criteria_cannot_match,
    exposure_criteria_values,
)
from products.experiments.backend.health.checks.exposure_filters import exposure_filters, exposure_filters_values
from products.experiments.backend.health.checks.exposure_rows_left_out import (
    exposure_rows_left_out,
    exposure_rows_left_out_values,
)
from products.experiments.backend.health.checks.filtered_exposures import (
    KEPT_SHARE_THRESHOLD,
    MINIMUM_EXPOSED_WITHOUT_FILTER,
    exposures_removed_by_test_account_filter,
    test_account_filter_values,
)
from products.experiments.backend.health.checks.flag_change_findings import flag_history_not_readable, history_values
from products.experiments.backend.health.checks.flag_state import flag_state, flag_state_values
from products.experiments.backend.health.checks.flag_variants import flag_variants_mismatch, flag_variants_values
from products.experiments.backend.health.checks.forced_variant import (
    forced_variant_release_condition,
    forced_variant_rows,
    forced_variant_values,
)
from products.experiments.backend.health.checks.metric_all_zero import (
    metric_all_zero,
    metric_all_zero_rows,
    metric_all_zero_values,
)
from products.experiments.backend.health.checks.metric_calculation_failed import (
    metric_calculation_failed,
    metric_calculation_values,
)
from products.experiments.backend.health.checks.metric_cannot_compile import (
    metric_cannot_compile,
    metric_compile_values,
)
from products.experiments.backend.health.checks.metric_event_not_ingested import (
    metric_event_not_ingested,
    metric_event_rows,
)
from products.experiments.backend.health.checks.metric_uses_feature_flag_called import (
    metric_uses_feature_flag_called,
    metric_uses_feature_flag_called_values,
)
from products.experiments.backend.health.checks.metrics_not_matured import (
    metrics_not_matured,
    metrics_not_matured_values,
)
from products.experiments.backend.health.checks.multiple_variants import (
    MULTIPLE_VARIANTS_MINIMUM_COUNT,
    MULTIPLE_VARIANTS_SHARE_THRESHOLD,
    multiple_variants_share,
    multiple_variants_values,
)
from products.experiments.backend.health.checks.new_flag_no_traffic import (
    new_flag_no_traffic,
    new_flag_no_traffic_values,
)
from products.experiments.backend.health.checks.no_metric import no_metric, no_metric_values
from products.experiments.backend.health.checks.pre_exposure_difference import (
    PRE_EXPOSURE_P_VALUE,
    pre_exposure_difference,
    pre_exposure_difference_rows,
    pre_exposure_difference_values,
)
from products.experiments.backend.health.checks.result_ready import SIGNIFICANT_DAYS, result_ready, result_ready_values
from products.experiments.backend.health.checks.rule_changed import (
    rule_changed_since_launch,
    rule_changed_since_launch_values,
)
from products.experiments.backend.health.checks.secondary_significance import (
    secondary_significance,
    secondary_significance_values,
)
from products.experiments.backend.health.checks.shared_flag import flag_shared, flag_shared_values
from products.experiments.backend.health.checks.split_changed import (
    split_changed_mid_run,
    split_changed_rows,
    split_changed_values,
)
from products.experiments.backend.health.checks.srm import (
    SAMPLE_RATIO_MISMATCH_P_VALUE,
    SRM_MINIMUM_SAMPLE_SIZE,
    srm,
    srm_values,
)
from products.experiments.backend.health.checks.stale_experiment import stale_experiment, stale_experiment_values
from products.experiments.backend.health.checks.unserved_variants import (
    UNSERVED_MINIMUM_COUNT,
    UNSERVED_SHARE_THRESHOLD,
    unserved_variant_exposures,
    unserved_variant_values,
)
from products.experiments.backend.health.checks.zero_exposures import zero_exposures, zero_exposures_values
from products.experiments.backend.health.context import HealthContext
from products.experiments.backend.health.delays import ZERO_EXPOSURES_GRACE_HOURS
from products.experiments.backend.health.skips import (
    NOT_ON_FLAG_RULE,
    RUNS_AFTER_LAUNCH,
    CheckOutcome,
    CheckRows,
    CheckSkip,
    CheckValues,
    not_applicable,
    not_checked,
)

_NOT_ON_FLAG_RULE = not_checked(NOT_ON_FLAG_RULE)


@frozen
class HealthCheck:
    key: ExperimentHealthCheckKey
    name: str
    # What the check looks for and why it matters. The tab shows it for every status, so it holds for every experiment.
    description: str
    run: Callable[[HealthContext], CheckOutcome]
    # What the check read, for every status. It doesn't run when `run` raised.
    read: Callable[[HealthContext], CheckValues] | None = None
    # How the check decides, for every status. None for a check without a numeric rule.
    rule: ExperimentHealthCheckRule | None = None
    # What the check read per variant, metric or flag change, under the same conditions as `read`.
    read_rows: Callable[[HealthContext], CheckRows] | None = None
    # What the check reports instead of running on an experiment on a feature flag rule, or None when it runs there.
    # A check runs there only when neither it nor a check it calls reads the flag's release conditions, variants,
    # history or calls, which a rule holds in another format.
    skip_on_flag_rule: CheckSkip | None = _NOT_ON_FLAG_RULE
    # Whether only an experiment on a feature flag rule lists the check. Other experiments don't show it at all, so
    # their list of checks stays the same as before rules existed.
    only_on_flag_rule: bool = False


EXPERIMENT_HEALTH_CHECKS: tuple[HealthCheck, ...] = (
    HealthCheck(
        key=ExperimentHealthCheckKey.FLAG_STATE,
        name="Flag state that doesn't match the experiment",
        description=(
            "Checks that the feature flag matches the experiment's status. A running experiment needs a flag that is "
            "on and serves every variant, or new users stop entering it. Before launch and after the end, a flag that "
            "serves variants shows them to users that the results don't count."
        ),
        run=flag_state,
        read=flag_state_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.FLAG_SHARED,
        name="Other experiments on the same flag",
        description=(
            "Looks for other running or draft experiments on the same feature flag. Pausing one, shipping a variant or "
            "changing the split changes the flag for all of them, and experiments that run at the same time can count "
            "the same users."
        ),
        run=flag_shared,
        read=flag_shared_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.FLAG_HISTORY,
        name="Unreadable flag history",
        description=(
            "Reads the feature flag's history since launch. The checks of changes since launch need it, so without it "
            "they can't tell whether a change affected the results."
        ),
        run=flag_history_not_readable,
        read=history_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.SPLIT_CHANGED_MID_RUN,
        name="Variant split changes since launch",
        description=(
            "Looks for changes to the variant split after users were first exposed. A change can move users who "
            "already saw one variant to another, which mixes their behavior across variants and biases the results."
        ),
        run=split_changed_mid_run,
        read=split_changed_values,
        read_rows=split_changed_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.BUCKETING_CHANGED_MID_RUN,
        name="Variant assignment changes since launch",
        description=(
            'Looks for changes after launch to how the flag assigns variants, such as its key or "Match by". Users who '
            "were already exposed can then get a new variant, which mixes their behavior across variants and biases "
            "the results."
        ),
        run=bucketing_changed_mid_run,
        read=bucketing_changed_values,
        read_rows=bucketing_changed_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.RELEASE_CONDITIONS_CHANGED_MID_RUN,
        name="Release condition changes since launch",
        description=(
            "Looks for release condition changes after users were first exposed, including a lower rollout. A change "
            "can let in other users, stop serving users who were already exposed, or move users to another variant, so "
            "the results mix two different setups."
        ),
        run=release_conditions_changed_mid_run,
        read=release_conditions_changed_values,
        read_rows=release_conditions_changed_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.RULE_CHANGED_SINCE_LAUNCH,
        name="Feature flag rule changes since launch",
        description=(
            "Compares the experiment's feature flag rule with the rule saved at launch: whether the rule is still an "
            "experiment rule, the flag's key, how the rule assigns variants, and the variant split. The results count "
            "exposures by the rule saved at launch, so a removed rule or a renamed flag stops new exposures from "
            "counting, and a new assignment or a changed split biases the results. A changed rollout or holdout "
            "passes."
        ),
        run=rule_changed_since_launch,
        skip_on_flag_rule=None,
        read=rule_changed_since_launch_values,
        only_on_flag_rule=True,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.FLAG_VARIANTS_MISMATCH,
        name="Flag variants not set up",
        description=(
            "Checks that the feature flag has the experiment's variants, including the baseline. Without them, PostHog "
            "can't assign users to the variants or compare the variants with the baseline."
        ),
        run=flag_variants_mismatch,
        read=flag_variants_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.FORCED_VARIANT_RELEASE_CONDITION,
        name="Release conditions that force a variant",
        description=(
            "Looks for release conditions that give users a fixed variant instead of a random one. The comparison is "
            "fair only for randomly assigned users, so a large override can bias the results."
        ),
        run=forced_variant_release_condition,
        skip_on_flag_rule=not_applicable(
            "Doesn't run on experiments on a feature flag rule, because a rule has no release conditions that set a "
            "variant"
        ),
        read=forced_variant_values,
        read_rows=forced_variant_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.NEW_FLAG_NO_TRAFFIC,
        name="Flag calls not received yet",
        description=(
            "Checks before launch that PostHog receives calls to the feature flag. The experiment counts users only "
            "after your code evaluates the flag, so a launch before then starts the running time without users."
        ),
        run=new_flag_no_traffic,
        read=new_flag_no_traffic_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.NO_METRIC,
        name="Metrics not set up",
        description=(
            "Checks that a launched experiment has at least one metric. Without a metric, the experiment counts "
            "exposures but has nothing to compare the variants on."
        ),
        run=no_metric,
        skip_on_flag_rule=None,
        read=no_metric_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRIC_EVENT_NOT_INGESTED,
        name="Metric events not received yet",
        description=(
            "Checks that the project receives the events that each metric uses. A metric whose event never arrives "
            "stays at zero, so it can't show a difference between the variants."
        ),
        run=metric_event_not_ingested,
        skip_on_flag_rule=None,
        read_rows=metric_event_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRIC_USES_FEATURE_FLAG_CALLED,
        name='Metrics on the event "$feature_flag_called"',
        description=(
            'Looks for metrics that use the event "$feature_flag_called". PostHog is reducing how long it keeps this '
            'event, so these metrics can lose their earlier data. Metrics on the event "$experiment_exposure" keep '
            "working."
        ),
        run=metric_uses_feature_flag_called,
        skip_on_flag_rule=None,
        read=metric_uses_feature_flag_called_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRIC_CANNOT_COMPILE,
        name="Invalid metric definitions",
        description=(
            "Builds the query of each metric without running it, to find definitions that can't be calculated. Such a "
            "metric shows no results until you fix it."
        ),
        run=metric_cannot_compile,
        skip_on_flag_rule=None,
        read=metric_compile_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRIC_CALCULATION_FAILED,
        name="Failed metric calculations",
        description=(
            "Reads the latest calculation of each metric and reports the ones that failed. A failed metric shows old "
            "results or none, and some failures repeat until you change the metric or a setting."
        ),
        run=metric_calculation_failed,
        skip_on_flag_rule=None,
        read=metric_calculation_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRIC_ALL_ZERO,
        name="Metrics at zero in every variant",
        description=(
            "Looks for metrics that stay at zero in every variant after enough users and time. This usually means that "
            "the metric events have a different ID than the exposures, so the metric can't show a difference."
        ),
        run=metric_all_zero,
        skip_on_flag_rule=None,
        read=metric_all_zero_values,
        read_rows=metric_all_zero_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.EXPOSURE_CRITERIA_CANNOT_MATCH,
        name="Exposure criteria that can't match",
        description=(
            "Checks that events can match the exposure criteria, for example that the project receives the custom "
            "exposure event. Criteria that no event matches leave the experiment without exposed users."
        ),
        run=exposure_criteria_cannot_match,
        read=exposure_criteria_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.EXPOSURE_FILTERS,
        name="Dynamic cohorts in the exposure criteria",
        description=(
            "Looks for dynamic cohorts in the exposure criteria. The results read a dynamic cohort's members at the "
            "time of the calculation, not at each user's exposure, so users who join or leave during the run can bias "
            "the results."
        ),
        run=exposure_filters,
        read=exposure_filters_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.EARLY_SIGNIFICANCE,
        name="Significance on a small sample",
        description=(
            "Compares a significant result with the smallest difference that the sample can reliably detect. A "
            "significant result on a small sample often shrinks or goes away as more users arrive, so a decision on it "
            "can ship the wrong variant."
        ),
        run=early_significance,
        skip_on_flag_rule=None,
        read=early_significance_values,
        read_rows=early_significance_rows,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.PRE_EXPOSURE_DIFFERENCE,
        name="Variants that differed before exposure",
        description=(
            "Compares the variants on the primary metric before each user's first exposure, from the pre-exposure "
            "values that CUPED reads. Random assignment gives variants whose users behave the same before exposure, "
            "so a difference means that the assignment or the exposure tracking favors one variant, which biases the "
            "results and the CUPED adjustment."
        ),
        run=pre_exposure_difference,
        skip_on_flag_rule=None,
        read=pre_exposure_difference_values,
        read_rows=pre_exposure_difference_rows,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.PRE_EXPOSURE_P_VALUE,
            threshold=PRE_EXPOSURE_P_VALUE,
            warns=ExperimentHealthRuleSide.BELOW,
            test=ExperimentHealthRuleTest.WELCH,
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.METRICS_NOT_MATURED,
        name="Metric windows not complete yet",
        description=(
            "Checks whether the primary metrics have results yet when the experiment waits for complete conversion or "
            "retention windows. A user counts only after their window passes, so a new experiment can show no results "
            "while nothing is wrong."
        ),
        run=metrics_not_matured,
        skip_on_flag_rule=None,
        read=metrics_not_matured_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.RESULT_READY,
        name="When to end the experiment",
        description=(
            f"Checks whether the primary metric has its answer: a variant that every result has shown as significant "
            f"for {SIGNIFICANT_DAYS} days or more, or as many users as the running time estimate needs without a "
            "significant variant. You can then end the experiment, or keep it running to measure more. It waits "
            f"{SIGNIFICANT_DAYS} days after launch and until the primary metric's conversion or retention window has "
            "passed, and doesn't run while a warning says that the results can be biased."
        ),
        run=result_ready,
        read=result_ready_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.SECONDARY_SIGNIFICANCE,
        name="Significant secondary metrics that chance can explain",
        description=(
            "Counts the secondary metrics that show a significant result while the primary metric shows none. The "
            "results test each secondary metric and variant on its own, so the more of them an experiment has, the "
            "more often one turns significant when no variant changes anything. The check says how often, and stays "
            "quiet when a result is too strong for chance to explain. It waits "
            f"{SIGNIFICANT_DAYS} days after launch, and doesn't run while a warning says that the results can be biased."
        ),
        run=secondary_significance,
        read=secondary_significance_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.STALE_EXPERIMENT,
        name=f"Experiment running past {DAILY_CALCULATION_DAYS} days",
        description=(
            f"Checks how long ago the experiment started. PostHog's daily calculation covers only the first "
            f"{DAILY_CALCULATION_DAYS} days after the start date, so after that the chart of results over time stops "
            "updating and PostHog sends no significance notifications."
        ),
        run=stale_experiment,
        skip_on_flag_rule=None,
        read=stale_experiment_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.SINCE_START_HOURS,
            threshold=DAILY_CALCULATION_DAYS * 24,
            warns=ExperimentHealthRuleSide.ABOVE,
        ),
    ),
)

# The exposure query runs these on its answer. They must not include the checks above: the exposure answer
# is cached for a day, and a flag edit would not clear their findings. `srm` reads the verdict of
# `split_changed_mid_run`, which only a split edit can change, and the variant overrides of the release conditions. The
# split and the release conditions are part of the exposure query's cache key. `unserved_variant_exposures` also reads
# whether the flag is on and when it was last saved. The page's query carries the flag's `active` and `version`, so an
# edit recalculates the page's answer, and a backend answer's older finding still holds for the users it counts.
# The billing limit checks read the organization's billing limits, whose ends the cache key carries while a limit holds.
EXPOSURE_HEALTH_CHECKS: tuple[HealthCheck, ...] = (
    HealthCheck(
        key=ExperimentHealthCheckKey.EVENTS_BILLING_LIMIT,
        name="Product analytics billing limit",
        description=(
            "Checks whether your organization reached its billing limit for product analytics. While the limit holds, "
            "PostHog drops the project's product analytics events, so a running experiment gets no new exposures or "
            "metric data from them."
        ),
        run=events_billing_limit,
        skip_on_flag_rule=None,
        read=events_billing_limit_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.FEATURE_FLAGS_BILLING_LIMIT,
        name="Feature flags billing limit",
        description=(
            "Checks whether your organization reached its billing limit for feature flags. While the limit holds, "
            "PostHog returns no flags to the project's flag requests, so a running experiment assigns no variant to "
            "new users."
        ),
        run=feature_flags_billing_limit,
        skip_on_flag_rule=None,
        read=feature_flags_billing_limit_values,
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.ZERO_EXPOSURES,
        name="Exposures not received since launch",
        description=(
            "Checks that users are exposed after launch. An experiment without exposures has no results, which usually "
            "means that your code doesn't evaluate the flag or that no event matches the exposure criteria."
        ),
        run=zero_exposures,
        skip_on_flag_rule=None,
        read=zero_exposures_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.EXPOSED_COUNT,
            threshold=1,
            warns=ExperimentHealthRuleSide.BELOW,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.SINCE_LAUNCH_HOURS, threshold=ZERO_EXPOSURES_GRACE_HOURS
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.TEST_ACCOUNT_FILTER_REMOVES_EXPOSURES,
        name="Test account filters that leave out most users",
        description=(
            "Compares the exposed users with and without the test account filters. Filters that leave out most users "
            "often match real users by mistake, so the results measure only a small part of your users."
        ),
        run=exposures_removed_by_test_account_filter,
        skip_on_flag_rule=None,
        read=test_account_filter_values,
        # The check also waits for `ZERO_EXPOSURES_GRACE_HOURS` after launch and stops at `FEW_EXPOSURES_LIMIT` exposed
        # users, because its count scans the exposure events. Those limits decide whether it runs, not what it finds,
        # so its reason states them and the rule leaves them out.
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.KEPT_BY_TEST_ACCOUNT_FILTER_PERCENTAGE,
            threshold=KEPT_SHARE_THRESHOLD,
            warns=ExperimentHealthRuleSide.BELOW,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.EXPOSED_WITHOUT_TEST_ACCOUNT_FILTER_COUNT,
                threshold=MINIMUM_EXPOSED_WITHOUT_FILTER,
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.SRM,
        name="Split of users across variants",
        description=(
            "Tests whether exposed users are divided across variants in the percentages of the variant split. A "
            "mismatch usually means that a variant override, the assignment or the tracking adds or loses users in "
            "one variant, which can bias the results."
        ),
        run=srm,
        read=srm_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.P_VALUE,
            threshold=SAMPLE_RATIO_MISMATCH_P_VALUE,
            warns=ExperimentHealthRuleSide.BELOW,
            test=ExperimentHealthRuleTest.CHI_SQUARED,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.COMPARED_COUNT, threshold=SRM_MINIMUM_SAMPLE_SIZE
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.UNSERVED_VARIANT_EXPOSURES,
        name="Exposures in variants that the flag doesn't serve",
        description=(
            "Counts the users first exposed in a variant that the feature flag doesn't serve, for example while the "
            "flag is off or after a variant's share is set to 0%. Their exposures carry a value that didn't come from "
            "the flag, so the variants compare users that the flag didn't assign, which can bias the results."
        ),
        run=unserved_variant_exposures,
        read=unserved_variant_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.UNSERVED_EXPOSED_PERCENTAGE,
            threshold=UNSERVED_SHARE_THRESHOLD,
            warns=ExperimentHealthRuleSide.ABOVE,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.UNSERVED_EXPOSED_COUNT, threshold=UNSERVED_MINIMUM_COUNT
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.BIAS_RISK_MULTIPLE_EXCLUDED,
        name="Bias from an uneven split",
        description=(
            "Looks for users exposed to multiple variants when the variant split is uneven. The results leave these "
            "users out, and the smaller variant loses a larger share of its users, which biases the comparison."
        ),
        run=bias_risk_multiple_excluded,
        read=bias_risk_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.MULTIPLE_VARIANT_PERCENTAGE,
            threshold=MULTIPLE_VARIANT_BIAS_THRESHOLD,
            warns=ExperimentHealthRuleSide.ABOVE,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.MULTIPLE_VARIANT_COUNT, threshold=MULTIPLE_VARIANT_BIAS_MINIMUM_COUNT
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.MULTIPLE_VARIANTS_SHARE,
        name="Users exposed to multiple variants",
        description=(
            "Counts the users exposed to more than one variant, which the results leave out. A high share usually "
            "means that one person has several IDs, and the variants can then lose different users, which biases the "
            "results."
        ),
        run=multiple_variants_share,
        skip_on_flag_rule=None,
        read=multiple_variants_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.MULTIPLE_VARIANT_PERCENTAGE,
            threshold=MULTIPLE_VARIANTS_SHARE_THRESHOLD,
            warns=ExperimentHealthRuleSide.ABOVE,
            minimum=ExperimentHealthRuleMinimum(
                value=ExperimentHealthValueKey.MULTIPLE_VARIANT_COUNT, threshold=MULTIPLE_VARIANTS_MINIMUM_COUNT
            ),
        ),
    ),
    HealthCheck(
        key=ExperimentHealthCheckKey.EXPOSURE_ROWS_LEFT_OUT,
        name="Exposure rows that don't count",
        description=(
            "Counts the rows of a warehouse-native exposure query that the exposures leave out: rows with a variant "
            "that is none of the experiment's variants, and rows with an empty entity_id. Such rows usually mean that "
            "the query returns the variant or the id in another form than the experiment expects, so users go "
            "uncounted."
        ),
        run=exposure_rows_left_out,
        skip_on_flag_rule=None,
        read=exposure_rows_left_out_values,
        rule=ExperimentHealthCheckRule(
            value=ExperimentHealthValueKey.LEFT_OUT_ROW_COUNT, threshold=0, warns=ExperimentHealthRuleSide.ABOVE
        ),
    ),
)

# The checks that run on the exposures of a warehouse-native experiment. The other exposure checks read the flag's
# calls and the exposure events, which a warehouse has neither of.
WAREHOUSE_NATIVE_EXPOSURE_HEALTH_CHECKS: tuple[HealthCheck, ...] = tuple(
    check for check in EXPOSURE_HEALTH_CHECKS if check.key == ExperimentHealthCheckKey.EXPOSURE_ROWS_LEFT_OUT
)


_CHECK_FAILED = "Couldn't check because the check failed"


def listed_on(check: HealthCheck, ctx: HealthContext) -> bool:
    """Whether the experiment of `ctx` shows the check in its list of checks."""
    return ctx.on_flag_rule or not check.only_on_flag_rule


def runs_on(check: HealthCheck, ctx: HealthContext) -> bool:
    """Whether `evaluate` runs the check on the experiment of `ctx`, rather than leaving it out or reporting a skip."""
    return listed_on(check, ctx) and _flag_rule_skip(check, ctx) is None


def _flag_rule_skip(check: HealthCheck, ctx: HealthContext) -> CheckSkip | None:
    return check.skip_on_flag_rule if ctx.on_flag_rule else None


def evaluate(
    ctx: HealthContext, checks: Sequence[HealthCheck], *, launched: HealthContext | None = None
) -> ExperimentHealth:
    """`launched` is the draft as it is when its launch succeeds. A check that runs only after launch then runs on it
    too, and its outcome replaces "Runs after launch". A check that couldn't check on it keeps "Runs after launch",
    because what it reads, such as the latest calculation or the flag history, loads only for a running experiment.
    On an experiment on a feature flag rule, a check with a `skip_on_flag_rule` doesn't run and reports that skip."""
    findings: list[ExperimentHealthFinding] = []
    results: list[ExperimentHealthCheckResult] = []
    checked_at = datetime.now(UTC)
    recorded = recording(ctx)
    recorded_launched = recording(launched) if launched is not None else None
    for check in checks:
        if not listed_on(check, ctx):
            continue
        skip = _flag_rule_skip(check, ctx)
        if skip is not None:
            results.append(_result(check, skip.status, skip.reason, {}, (), checked_at))
            continue
        read_from = recorded
        with recorded_inputs() as read:
            try:
                outcome = check.run(recorded)
                if recorded_launched is not None and _runs_after_launch(outcome):
                    launched_outcome = check.run(recorded_launched)
                    if not _not_checked(launched_outcome):
                        outcome, read_from = launched_outcome, recorded_launched
            except Exception as error:
                # The findings ride on the health action, the exposure answer and `experiment launched`, so one
                # failing check must not fail them or hide the findings of the other checks.
                capture_exception(error)
                failed_as_of = earliest_data_end(read, checked_at)
                results.append(
                    _result(check, ExperimentHealthCheckStatus.NOT_CHECKED, _CHECK_FAILED, {}, (), failed_as_of)
                )
                continue
            values = _read(check.read, read_from, {})
            rows = _read(check.read_rows, read_from, ())
        as_of = earliest_data_end(read, checked_at)
        match outcome:
            case CheckSkip(status=status, reason=reason):
                results.append(_result(check, status, reason, values, rows, as_of))
            case ExperimentHealthFinding():
                findings.append(replace(outcome, check=check.key))
                results.append(_result(check, ExperimentHealthCheckStatus.FINDING, None, values, rows, as_of))
            case None:
                results.append(_result(check, ExperimentHealthCheckStatus.PASSED, None, values, rows, as_of))
            case _:
                assert_never(outcome)
    return ExperimentHealth(findings=tuple(findings), checks=tuple(results))


def _runs_after_launch(outcome: CheckOutcome) -> bool:
    return isinstance(outcome, CheckSkip) and outcome.reason == RUNS_AFTER_LAUNCH


def _not_checked(outcome: CheckOutcome) -> bool:
    return isinstance(outcome, CheckSkip) and outcome.status == ExperimentHealthCheckStatus.NOT_CHECKED


def not_checked_health(checks: Sequence[HealthCheck], reason: str) -> ExperimentHealth:
    """Every check as not checked with one reason, for an experiment whose inputs no check can read. An empty list
    would read as an experiment without checks, which hides that its problems go unreported."""
    checked_at = datetime.now(UTC)
    return ExperimentHealth(
        findings=(),
        checks=tuple(
            _result(check, ExperimentHealthCheckStatus.NOT_CHECKED, reason, {}, (), checked_at) for check in checks
        ),
    )


def _read[T: (CheckValues, CheckRows)](read: Callable[[HealthContext], T] | None, ctx: HealthContext, empty: T) -> T:
    if read is None:
        return empty
    try:
        return read(ctx)
    except Exception as error:
        # The values only explain the status, so a failed read keeps the status and shows no values.
        capture_exception(error)
        return empty


def _result(
    check: HealthCheck,
    status: ExperimentHealthCheckStatus,
    reason: str | None,
    values: CheckValues,
    rows: CheckRows,
    as_of: datetime,
) -> ExperimentHealthCheckResult:
    return ExperimentHealthCheckResult(
        key=check.key,
        name=check.name,
        description=check.description,
        status=status,
        reason=reason,
        values=values,
        rule=check.rule,
        rows=rows,
        as_of=as_of,
    )
