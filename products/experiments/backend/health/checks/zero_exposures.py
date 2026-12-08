from datetime import UTC

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingActionKind,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.checks.billing_limit import (
    events_billing_limit_drops_exposures,
    feature_flags_billing_limit_holds,
)
from products.experiments.backend.health.checks.exposure_criteria import (
    EXPOSURE_EVENT_NOT_INGESTED,
    exposure_criteria_cannot_match,
)
from products.experiments.backend.health.checks.rule_changed import rule_changed_since_launch
from products.experiments.backend.health.context import (
    ExposureEvents,
    ExposureTotals,
    HealthContext,
    LibraryFlagCalls,
    RuleSinceLaunch,
)
from products.experiments.backend.health.delays import LAST_CALLED_AT_LAG, ZERO_EXPOSURES_GRACE_HOURS
from products.experiments.backend.health.skips import (
    RUNS_AFTER_LAUNCH,
    CheckOutcome,
    CheckSkip,
    CheckValues,
    not_applicable,
)

# pinned: the finding's subcodes. The page sends them as `finding_subcode` on the health finding events.
EXPERIMENT_PAUSED = "experiment_paused"
FLAG_NOT_CALLED = "flag_not_called"
CALLS_NOT_COUNTED = "calls_not_counted"
CUSTOM_EXPOSURE_NOT_MATCHED = "custom_exposure_not_matched"
SDK_WITHOUT_RULE_SUPPORT = "sdk_without_rule_support"
RULE_NOT_MATCHED = "rule_not_matched"
RULE_PAUSED = "rule_paused"
RULE_ASSIGNS_NO_VARIANT = "rule_assigns_no_variant"
FLAG_OFF = "flag_off"
# pinned: the finding's `reason`.
TEST_ACCOUNT_FILTER = "test_account_filter"

REPORTED_BY_RULE_CHANGES = "The feature flag rule changes check reports why no users are exposed"

# The exposure query scans the flag's calls of this last part of the run, which bounds the cost of the scan. No user
# was exposed during the whole run, so the latest calls name the cause as well as older ones.
FLAG_CALLS_WINDOW_HOURS = 24
_LIBRARIES_NAMED = 3
# posthog-js names itself `web` in `$lib`, which readers don't know as an SDK.
_LIBRARY_NAMES = {"web": "posthog-js"}


def reads_exposed_without_test_account_filter(ctx: HealthContext) -> bool:
    """Whether `zero_exposures` reports flag calls that count as no exposure, which the test account filter can
    explain. The exposure query counts the exposures without the filter only then, because the count scans the
    exposure events."""
    outcome = zero_exposures(ctx)
    return isinstance(outcome, ExperimentHealthFinding) and outcome.subcode == CALLS_NOT_COUNTED


def reads_flag_calls_by_library(ctx: HealthContext) -> bool:
    """Whether `zero_exposures` reads the calls of the flag of a rule-linked experiment by SDK version. The exposure
    query scans the flag's calls only then."""
    exposures = ctx.exposures
    if (
        not ctx.on_flag_rule
        or not ctx.can_read_flag_calls
        or exposures is None
        or exposures.flag_calls_by_library is not None
    ):
        return False
    return (
        isinstance(zero_exposures(ctx), ExperimentHealthFinding)
        and _rule_cause_without_calls(ctx, {}, exposures.unit) is None
    )


def zero_exposures_values(ctx: HealthContext) -> CheckValues:
    exposures = ctx.exposures
    if exposures is None:
        return {}
    hours = exposures.hours_since_launch
    values = {
        ExperimentHealthValueKey.EXPOSED_COUNT: exposures.total,
        ExperimentHealthValueKey.SINCE_LAUNCH_HOURS: None if hours is None else round(hours, 1),
    }
    last_called_at = ctx.flag_last_called_at
    # The flag's calls tell why nobody is exposed only when the exposures count them.
    if ctx.exposure_events is None or ctx.exposure_events.required_flag_key is None or last_called_at is None:
        return values
    return {**values, ExperimentHealthValueKey.FLAG_LAST_CALLED_AT: last_called_at.astimezone(UTC).isoformat()}


def zero_exposures(ctx: HealthContext) -> CheckOutcome:
    exposures = ctx.exposures
    if exposures is None or exposures.hours_since_launch is None or not ctx.is_launched:
        return not_applicable(RUNS_AFTER_LAUNCH)
    if exposures.hours_since_launch < ZERO_EXPOSURES_GRACE_HOURS:
        return not_applicable(f"Runs {ZERO_EXPOSURES_GRACE_HOURS} hours after launch")
    if exposures.total > 0:
        return None
    evidence: dict[str, int | str] = {"hours_since_launch": int(exposures.hours_since_launch)}
    unit = exposures.unit
    if ctx.on_flag_rule:
        return _rule_zero_exposures(ctx, exposures, evidence, unit)
    # Criteria that no event can match leave nobody exposed, and the exposure criteria check names that cause. This
    # check calls it rather than repeating its rules, so exactly one of the two reports the experiment.
    if isinstance(exposure_criteria_cannot_match(ctx), ExperimentHealthFinding):
        return not_applicable("The exposure criteria check reports why no users are exposed")
    # The cause reads the flag besides the cached exposure answer. The page recomputes that answer on each load while it
    # holds fewer than 50 exposures, so the cause is as fresh as the zero.
    flag = ctx.flag
    # Deleting a flag changes its key, so its calls stop moving `last_called_at`. The flag-state check reports the
    # deletion.
    if flag is None or flag.deleted:
        return _cause_unknown(evidence, unit, ended=ctx.has_ended)
    paused_or_limited = _paused_or_billing_limited(ctx, evidence, unit)
    if paused_or_limited is not None:
        return paused_or_limited
    events = ctx.exposure_events
    if events is None:
        return _cause_unknown(evidence, unit, ended=ctx.has_ended)
    if events.required_flag_key is None:
        return _custom_exposure_not_counted(ctx, events, evidence, unit)
    flag_key = events.required_flag_key
    if ctx.flag_called_during_run is False:
        return _flag_not_called(ctx, flag_key, unit, evidence)
    if ctx.flag_called_during_run is True:
        exposed_without_filter = exposures.exposed_without_test_account_filter
        if exposed_without_filter is not None:
            evidence["exposed_without_test_account_filter"] = exposed_without_filter
        if exposed_without_filter:
            return _test_accounts_filtered_out(
                exposed_without_filter,
                flag_key,
                unit,
                team_only="the release conditions may include only your team",
                ended=ctx.has_ended,
                evidence=evidence,
            )
        activation = (
            f' With the activation "{events.activation}" set, a {unit} also needs a matching event after the flag call.'
            if events.activation
            else ""
        )
        if ctx.has_ended:
            group_rule = " A call counts only when it carries the group." if unit == "group" else ""
            title = f"No {unit}s exposed, although the feature flag was called"
            detail = (
                f"No {unit}s were exposed while the experiment ran, although PostHog recorded calls of the feature "
                f'flag "{flag_key}" in that time. A call counts when the flag returns one of the experiment\'s '
                f"variants and the {unit} passes the exposure criteria.{group_rule}{activation} Check that the "
                f"exposure criteria, such as the test account filter, don't leave out your {unit}s."
            )
        else:
            # Calls made before the group is set carry no group key, and the exposure query drops them.
            group_rule = (
                " A call counts only when it carries the group, so set the group before your code reads the flag."
                if unit == "group"
                else ""
            )
            title = f"No {unit}s exposed, although the feature flag is called"
            detail = (
                f'PostHog has recorded calls of the feature flag "{flag_key}" during the experiment, but none of them '
                "counts as an exposure. A call counts when the flag returns one of the experiment's variants and the "
                f"{unit} passes the exposure criteria.{group_rule}{activation} Check that the flag's release "
                f"conditions include your {unit}s, and that the exposure criteria, such as the test account filter, "
                "don't leave them out."
            )
        return _finding(
            subcode=CALLS_NOT_COUNTED,
            severity=ExperimentHealthFindingSeverity.WARNING,
            title=title,
            detail=detail,
            evidence=evidence,
            actions=(
                ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG,
                ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,
            ),
        )
    return _cause_unknown(evidence, unit, ended=ctx.has_ended)


def _flag_not_called(
    ctx: HealthContext, flag_key: str, unit: str, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    no_call_recorded = (
        "Reading only a payload or a list of all flags records no call, and neither does a call with send_event "
        "set to false."
    )
    if ctx.has_ended:
        title = f"No {unit}s exposed: the feature flag had no recorded calls"
        detail = (
            f"No {unit}s were exposed while the experiment ran, because PostHog didn't record a call of the feature "
            f'flag "{flag_key}" in that time. {unit.capitalize()}s are counted when your code reads this flag\'s '
            f"value. {no_call_recorded}"
        )
    else:
        title = f"No {unit}s exposed: the feature flag has no recorded calls"
        detail = (
            f'PostHog hasn\'t recorded a call of the feature flag "{flag_key}" during the experiment, so nobody is '
            f"counted as exposed. {unit.capitalize()}s are counted when your code reads this flag's value, for "
            "example with getFeatureFlag in the browser or with get_flag on the result of evaluate_flags in Python. "
            f"{no_call_recorded} New calls can take up to {LAST_CALLED_AT_LAG} to show up here."
        )
        if ctx.is_paused:
            detail += " The experiment is also paused, and resuming it exposes nobody until your code reads the flag."
    # Info after the end, because no change to the code can expose more users then, so the finding only explains
    # the empty results.
    return _finding(
        subcode=FLAG_NOT_CALLED,
        severity=ExperimentHealthFindingSeverity.INFO if ctx.has_ended else ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=() if ctx.has_ended else (ExperimentHealthFindingActionKind.SHOW_SETUP_CODE,),
    )


def _paused_or_billing_limited(
    ctx: HealthContext, evidence: dict[str, int | str], unit: str
) -> ExperimentHealthFinding | CheckSkip | None:
    """The outcome when a pause or a billing limit explains why nobody is exposed, or None when neither does."""
    events = ctx.exposure_events
    # A flag that no code called since launch exposes nobody after a resume either, so the missing calls are the cause.
    never_called = events is not None and events.required_flag_key is not None and ctx.flag_called_during_run is False
    if ctx.is_paused and not never_called:
        # Info, because the flag-state check already reports the pause, and a pause needs no fix.
        return _finding(
            subcode=EXPERIMENT_PAUSED,
            severity=ExperimentHealthFindingSeverity.INFO,
            title=f"No {unit}s exposed: the experiment is paused",
            detail=(
                "The experiment is paused, so its feature flag serves no variants and nobody is counted as exposed. "
                f"Resume the experiment to expose {unit}s."
            ),
            evidence=evidence,
            actions=(),
        )
    return _billing_limited(ctx)


def _billing_limited(ctx: HealthContext) -> CheckSkip | None:
    # The billing limit checks name the limit, and every cause after this would blame the setup. While the feature flags
    # limit holds, server SDKs keep sending flag calls without a variant, so a flag call recorded during the run doesn't
    # rule that limit out.
    if feature_flags_billing_limit_holds(ctx):
        return not_applicable("The feature flags billing limit check reports why no users are exposed")
    # A flag call recorded during the run means that capture took events after launch, so the events limit began later
    # and doesn't explain why none of those calls counted.
    if ctx.flag_called_during_run is not True and events_billing_limit_drops_exposures(ctx):
        return not_applicable("The product analytics billing limit check reports why no users are exposed")
    return None


def _rule_zero_exposures(
    ctx: HealthContext, exposures: ExposureTotals, evidence: dict[str, int | str], unit: str
) -> CheckOutcome:
    """The cause for an experiment on a feature flag rule. It counts only the `$experiment_exposure` events that carry
    its rule ID, which only an SDK version that reads flags with rules sends, so the flag's calls alone don't count."""
    outcome = _rule_cause_without_calls(ctx, evidence, unit)
    if outcome is not None:
        return outcome
    calls = exposures.flag_calls_by_library
    rule = ctx.rule_since_launch
    if not calls or rule is None:
        return _cause_unknown(evidence, unit, ended=ctx.has_ended)
    return _rule_cause_from_calls(ctx, exposures, calls, rule.flag_key, unit, evidence)


def _rule_cause_without_calls(ctx: HealthContext, evidence: dict[str, int | str], unit: str) -> CheckOutcome | None:
    """The cause that the experiment and its flag name, or None when only the flag's calls can name one."""
    rule = ctx.rule_since_launch
    if rule is None:
        return _cause_unknown(evidence, unit, ended=ctx.has_ended)
    changed = _rule_changed(ctx, rule, evidence, unit)
    if changed is not None:
        return changed
    # A flag that no code called exposes nobody once turned on or resumed, so the missing calls are the cause.
    if ctx.is_paused and ctx.flag_called_during_run is not False:
        return _finding(
            subcode=FLAG_OFF,
            severity=ExperimentHealthFindingSeverity.WARNING,
            title=f"No {unit}s exposed: the feature flag is off",
            detail=(
                f'The feature flag "{rule.flag_key}" is off, so it serves no variants and nobody is counted as '
                f"exposed. Turn the flag on to expose {unit}s."
            ),
            evidence=evidence,
            actions=(ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG,),
        )
    # After the end the flag often holds the shipped decision, so only the calls of the run can tell a pause.
    rule_paused_now = rule.now is not None and rule.now.paused
    if rule_paused_now and not ctx.has_ended and ctx.flag_called_during_run is not False:
        return _rule_paused(rule.flag_key, unit, ended=False, evidence=evidence)
    limited = _billing_limited(ctx)
    if limited is not None:
        return limited
    if ctx.flag_called_during_run is False:
        return _flag_not_called(ctx, rule.flag_key, unit, evidence)
    return None


def _rule_changed(
    ctx: HealthContext, rule: RuleSinceLaunch, evidence: dict[str, int | str], unit: str
) -> CheckOutcome | None:
    """The outcome when the flag no longer serves the rule saved at launch, or None when it does."""
    if rule.flag_deleted:
        return _cause_unknown(evidence, unit, ended=ctx.has_ended)
    if rule.now is not None and rule.flag_key == (rule.at_launch.flag_key or rule.flag_key):
        return None
    # The rule changes check names a removed rule or a renamed flag only while the experiment runs, because after the
    # end the flag often holds the shipped decision. The change may then come after the end, so it explains nothing.
    if isinstance(rule_changed_since_launch(ctx), ExperimentHealthFinding):
        return not_applicable(REPORTED_BY_RULE_CHANGES)
    return _cause_unknown(evidence, unit, ended=ctx.has_ended)


def _rule_cause_from_calls(
    ctx: HealthContext,
    exposures: ExposureTotals,
    calls: tuple[LibraryFlagCalls, ...],
    flag_key: str,
    unit: str,
    evidence: dict[str, int | str],
) -> ExperimentHealthFinding:
    ended = ctx.has_ended
    calls_reading_rules = sum(library.calls_reading_rules for library in calls)
    rule_calls = sum(library.rule_calls for library in calls)
    rule_paused_calls = sum(library.rule_paused_calls for library in calls)
    evidence["flag_calls"] = sum(library.calls for library in calls)
    evidence["calls_reading_rules"] = calls_reading_rules
    evidence["rule_calls"] = rule_calls
    if not calls_reading_rules:
        return _sdk_without_rule_support(calls, flag_key, unit, ended=ended, evidence=evidence)
    if not rule_calls:
        rule_now = ctx.rule_since_launch.now if ctx.rule_since_launch is not None else None
        # After the end the flag often holds the shipped decision, so a rollout of 0% then may come after the run.
        rollout_off = not ended and rule_now is not None and rule_now.rollout_percentage == 0
        without_rules = [library for library in calls if not library.calls_reading_rules]
        return _rule_not_matched(
            flag_key, unit, ended=ended, rollout_off=rollout_off, without_rules=without_rules, evidence=evidence
        )
    if rule_paused_calls == rule_calls:
        # A running experiment whose rule isn't paused now was resumed after these calls.
        return (
            _rule_paused(flag_key, unit, ended=True, evidence=evidence)
            if ended
            else _cause_unknown(evidence, unit, ended=False)
        )
    # An SDK that sends no reason code leaves these counts short, so the rule then reads as assigning variants.
    if sum(library.rule_calls_without_variant for library in calls) == rule_calls:
        return _rule_assigns_no_variant(flag_key, unit, ended=ended, evidence=evidence)
    exposed_without_filter = exposures.exposed_without_test_account_filter
    if exposed_without_filter is not None:
        evidence["exposed_without_test_account_filter"] = exposed_without_filter
    if exposed_without_filter:
        return _test_accounts_filtered_out(
            exposed_without_filter,
            flag_key,
            unit,
            team_only="the experiment's rule may target only your team",
            ended=ended,
            evidence=evidence,
        )
    # Name the test account filter only while it may be the cause: it applies, and the count without it is unknown.
    may_filter_test_accounts = exposures.filters_test_accounts and exposed_without_filter is None
    return _rule_calls_not_counted(
        flag_key, unit, ended=ended, name_test_filter=may_filter_test_accounts, evidence=evidence
    )


def _rule_calls_not_counted(
    flag_key: str, unit: str, *, ended: bool, name_test_filter: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    criteria = (
        "the exposure criteria, such as the test account filter," if name_test_filter else "the exposure criteria"
    )
    counted = (
        "The SDK sends an exposure event when the rule assigns a variant, and the experiment counts it when the "
        f"{unit} passes the exposure criteria. Check that {criteria} don't leave out your {unit}s."
    )
    if ended:
        title = f"No {unit}s exposed, although the experiment's rule assigned variants"
        detail = (
            f"No {unit}s were exposed while the experiment ran, although the experiment's rule answered calls of the "
            f'feature flag "{flag_key}". {counted}'
        )
    else:
        title = f"No {unit}s exposed, although the experiment's rule assigns variants"
        detail = (
            f'The experiment\'s rule answers calls of the feature flag "{flag_key}", but no exposure event of the rule '
            f"counts. {counted}"
        )
    return _finding(
        subcode=CALLS_NOT_COUNTED,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=(ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,),
    )


def _sdk_without_rule_support(
    calls: tuple[LibraryFlagCalls, ...], flag_key: str, unit: str, *, ended: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    libraries = ", ".join(_library_name(library) for library in calls[:_LIBRARIES_NAMED])
    evidence["libraries"] = libraries
    # The calls show which SDK versions send rule details, not whether a user got a variant.
    counted_events = (
        "An SDK version can serve the rule's variants without sending these events, and an experiment on a feature "
        "flag rule counts only the exposure events that carry the rule's ID."
    )
    if ended:
        title = f"No {unit}s exposed: the SDKs that called the flag sent no exposure events for rules"
        detail = (
            f"No {unit}s were exposed while the experiment ran. PostHog recorded calls of the feature flag "
            f'"{flag_key}" in the last {FLAG_CALLS_WINDOW_HOURS} hours of the experiment, but none came from an SDK '
            f"version that sends exposure events for feature flag rules. Most calls came from {libraries}. "
            f"{counted_events}"
        )
    else:
        title = f"No {unit}s exposed: the SDKs that call the flag send no exposure events for rules"
        detail = (
            f'PostHog recorded calls of the feature flag "{flag_key}" in the last {FLAG_CALLS_WINDOW_HOURS} hours, but '
            f"none came from an SDK version that sends exposure events for feature flag rules. Most calls came from "
            f"{libraries}. {counted_events} Upgrade the PostHog SDKs that read this flag to a version that sends "
            "exposure events for feature flag rules."
        )
    # Info after the end, because no change to the code can expose more users then, so the finding only explains the
    # empty results.
    return _finding(
        subcode=SDK_WITHOUT_RULE_SUPPORT,
        severity=ExperimentHealthFindingSeverity.INFO if ended else ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=() if ended else (ExperimentHealthFindingActionKind.SHOW_SETUP_CODE,),
    )


def _rule_not_matched(
    flag_key: str,
    unit: str,
    *,
    ended: bool,
    rollout_off: bool,
    without_rules: list[LibraryFlagCalls],
    evidence: dict[str, int | str],
) -> ExperimentHealthFinding:
    # Calls from these SDK versions carry no rule ID, so the experiment's rule may have answered them unseen.
    sdks = ""
    if without_rules:
        names = ", ".join(_library_name(library) for library in without_rules[:_LIBRARIES_NAMED])
        sdks = (
            f" Some calls came from SDK versions that send no exposure events for feature flag rules, such as {names}."
        )
        if not ended:
            sdks += f" If your {unit}s use these, upgrade them."
    if ended:
        title = f"No {unit}s exposed: the experiment's rule answered none of the flag's calls"
        detail = (
            f"No {unit}s were exposed while the experiment ran. PostHog recorded calls of the feature flag "
            f'"{flag_key}" in the last {FLAG_CALLS_WINDOW_HOURS} hours of the experiment from SDKs that send exposure '
            "events for feature flag rules, but the experiment's rule answered none of them. Another rule of the flag "
            f"answered them, or no rule did.{sdks}"
        )
    elif rollout_off:
        title = f"No {unit}s exposed: the experiment's rule has a rollout of 0%"
        detail = (
            f'The experiment\'s rule on the feature flag "{flag_key}" enrolls none of the {unit}s that it targets, so '
            f"their calls go on to the rules after it. Raise the rule's rollout percentage to expose {unit}s.{sdks}"
        )
    else:
        title = f"No {unit}s exposed: the experiment's rule answers none of the flag's calls"
        detail = (
            f'PostHog recorded calls of the feature flag "{flag_key}" in the last {FLAG_CALLS_WINDOW_HOURS} hours from '
            "SDKs that send exposure events for feature flag rules, but the experiment's rule answered none of them. "
            f"Another rule of the flag answered them, or no rule did. Check that the experiment's rule targets your "
            f"{unit}s and that no rule before it serves them first.{sdks}"
        )
    return _rule_finding(RULE_NOT_MATCHED, title, detail, ended=ended, evidence=evidence)


def _rule_paused(flag_key: str, unit: str, *, ended: bool, evidence: dict[str, int | str]) -> ExperimentHealthFinding:
    if ended:
        title = f"No {unit}s exposed: the experiment's rule was paused"
        detail = (
            f"No {unit}s were exposed while the experiment ran. The experiment's rule on the feature flag "
            f'"{flag_key}" was paused in the last {FLAG_CALLS_WINDOW_HOURS} hours of the experiment, so it served no '
            "variants."
        )
    else:
        title = f"No {unit}s exposed: the experiment's rule is paused"
        detail = (
            f'The experiment\'s rule on the feature flag "{flag_key}" is paused, so it serves no variants and nobody '
            f"is counted as exposed. Resume the rule on the feature flag to expose {unit}s."
        )
    return _rule_finding(RULE_PAUSED, title, detail, ended=ended, evidence=evidence)


def _rule_assigns_no_variant(
    flag_key: str, unit: str, *, ended: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    if ended:
        title = f"No {unit}s exposed: the experiment's rule assigned no variants"
        detail = (
            f"No {unit}s were exposed while the experiment ran. The experiment's rule answered calls of the feature "
            f'flag "{flag_key}", but its rollout percentage or its holdout left out every {unit} that called the flag.'
        )
    else:
        title = f"No {unit}s exposed: the experiment's rule assigns no variants"
        detail = (
            f'The experiment\'s rule answers calls of the feature flag "{flag_key}", but its rollout percentage or its '
            f"holdout leaves out every {unit} that calls the flag, so nobody is counted as exposed. Open the feature "
            "flag and check the rule's rollout percentage and holdout."
        )
    return _rule_finding(RULE_ASSIGNS_NO_VARIANT, title, detail, ended=ended, evidence=evidence)


def _rule_finding(
    subcode: str, title: str, detail: str, *, ended: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    # Info after the end, because no change to the rule can expose more users then, so the finding only explains the
    # empty results.
    return _finding(
        subcode=subcode,
        severity=ExperimentHealthFindingSeverity.INFO if ended else ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=() if ended else (ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG,),
    )


def _library_name(library: LibraryFlagCalls) -> str:
    name = _LIBRARY_NAMES.get(library.library, library.library) or "an unknown SDK"
    return f"{name} {library.version}" if library.version else name


def _custom_exposure_not_counted(
    ctx: HealthContext, events: ExposureEvents, evidence: dict[str, int | str], unit: str
) -> ExperimentHealthFinding:
    if events.custom_event is not None and ctx.events_received.get(events.custom_event) is False:
        return _exposure_event_not_ingested(events.custom_event, unit, ended=ctx.has_ended, evidence=evidence)
    # A custom event or an action carries the variant in a property that client SDKs add to every event, so the
    # flag's calls say nothing about these exposures.
    sender = "a member sends" if unit == "group" else "they send"
    if events.custom_event is not None:
        counted = f'{sender} the event "{events.custom_event}"'
    else:
        counted = f"{sender} an event that matches the exposure action"
    rule = (
        f"{unit.capitalize()}s are counted as exposed when {counted} with one of the experiment's variants in "
        f'the property "{events.variant_property}".'
    )
    if ctx.has_ended:
        title = f"No {unit}s exposed: no events matched the exposure criteria"
        detail = (
            f"No {unit}s were exposed while the experiment ran, because no event matched the exposure criteria. "
            f"{rule} If your code sent the event, check that the exposure criteria, such as the test account "
            f"filter, don't leave out your {unit}s."
        )
    else:
        title = f"No {unit}s exposed: no events match the exposure criteria"
        detail = (
            f"{rule} No event has matched during the experiment, so nobody is counted. Check that your code sends "
            "the event with the variant, and that the exposure criteria, such as the test account filter, don't "
            f"leave out your {unit}s."
        )
    # A warning also after the end, because the exposure query reruns over the events up to the end, so a fix to
    # the exposure criteria brings back the results.
    return _finding(
        subcode=CUSTOM_EXPOSURE_NOT_MATCHED,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=(ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,),
    )


def _exposure_event_not_ingested(
    event: str, unit: str, *, ended: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    # The exposure criteria check names this cause while the experiment runs, and stops at the end. This check reports
    # it after the end, and while the experiment runs only when that check skips, such as on an archived experiment.
    advice = "Check that your code sends the event with exactly this name, or change the exposure criteria."
    if ended:
        title = f"No {unit}s exposed: this project never received the exposure event"
        detail = (
            f"No {unit}s were exposed while the experiment ran, because the exposure criteria count the event "
            f'"{event}", and this project has never received it. {advice}'
        )
    else:
        title = f"No {unit}s exposed: this project hasn't received the exposure event"
        detail = (
            f'The exposure criteria count the event "{event}", which this project hasn\'t received, so nobody is '
            f"counted as exposed. {advice}"
        )
    # A warning also after the end, because the exposure query reruns over the events up to the end, so criteria that
    # name the event your code sent bring back the results.
    return _finding(
        subcode=EXPOSURE_EVENT_NOT_INGESTED,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence={**evidence, "event": event},
        actions=(ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,),
    )


def _test_accounts_filtered_out(
    exposed: int, flag_key: str, unit: str, *, team_only: str, ended: bool, evidence: dict[str, int | str]
) -> ExperimentHealthFinding:
    exposed_units = f"the only {unit}" if exposed == 1 else f"all {exposed:,} {unit}s"
    served = f'{exposed_units} that got a variant of the feature flag "{flag_key}"'
    turn_off = '"Filter out internal and test users" in the exposure criteria'
    # When the filters match every user who got a variant, usually only the team's own users got one, and the filter
    # then works as intended.
    if ended:
        title = f"No {unit}s exposed: the test account filter removed all of them"
        detail = (
            f"No {unit}s were exposed while the experiment ran, because the exposure criteria filter out test "
            f"accounts, and the project's test account filters matched {served}. If these were your own team's "
            f"{unit}s, the experiment didn't reach other {unit}s. Otherwise turn off {turn_off} to count them."
        )
        actions: tuple[ExperimentHealthFindingActionKind, ...] = (
            ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,
        )
    else:
        title = f"No {unit}s exposed: the test account filter removes all of them"
        detail = (
            f"The exposure criteria filter out test accounts, and the project's test account filters match {served} "
            "during the experiment, so nobody is counted as exposed. If these are your own team's "
            f"{unit}s, the experiment hasn't reached other {unit}s yet. The code that reads the flag may only run in "
            f"development, or {team_only}. Otherwise change the project's test "
            f"account filters so that they don't match your {unit}s, or turn off {turn_off}."
        )
        # The exposure criteria come first: the filter is the cause, and the flag matters only when its release
        # conditions include just the team's own users.
        actions = (
            ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,
            ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG,
        )
    return _finding(
        subcode=CALLS_NOT_COUNTED,
        reason=TEST_ACCOUNT_FILTER,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=actions,
    )


def _cause_unknown(evidence: dict[str, int | str], unit: str, *, ended: bool) -> ExperimentHealthFinding:
    if ended:
        detail = (
            f"No {unit}s were exposed while the experiment ran, so it shows no results. "
            f"{unit.capitalize()}s are counted when the exposure event is sent for them. If your code sent it, "
            "check that the exposure criteria match the events it sent."
        )
    else:
        detail = (
            f"No {unit}s have been exposed to this experiment, so it shows no results. "
            f"{unit.capitalize()}s are counted when the exposure event is sent for them. Check that your code "
            "evaluates the linked feature flag and that the exposure criteria match the events you send."
        )
    # Info after the end, because with the cause unknown the finding names no fix that is sure to bring back results.
    return _finding(
        subcode=None,
        severity=ExperimentHealthFindingSeverity.INFO if ended else ExperimentHealthFindingSeverity.WARNING,
        title=f"No {unit}s exposed",
        detail=detail,
        evidence=evidence,
        actions=(ExperimentHealthFindingActionKind.EDIT_EXPOSURE_CRITERIA,),
    )


def _finding(
    *,
    subcode: str | None,
    reason: str | None = None,
    severity: ExperimentHealthFindingSeverity,
    title: str,
    detail: str,
    evidence: dict[str, int | str],
    actions: tuple[ExperimentHealthFindingActionKind, ...],
) -> ExperimentHealthFinding:
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.ZERO_EXPOSURES,
        subcode=subcode,
        reason=reason,
        severity=severity,
        title=title,
        detail=detail,
        evidence=evidence,
        actions=actions,
        diagnostic_ref=None,
    )
