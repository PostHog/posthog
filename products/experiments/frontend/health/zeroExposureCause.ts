import { dayjs } from 'lib/dayjs'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import type { ExperimentHealthFindingCode } from './experimentHealthFindingEvents'
import type { HealthPanelFinding } from './healthPanelFindings'

// `zero_exposures` hands the experiment to these checks when they explain the missing exposures, so exactly one of them
// reports it.
const CAUSE_CODES: readonly ExperimentHealthFindingCode[] = [
    'zero_exposures',
    'rule_changed_since_launch',
    'exposure_criteria_cannot_match',
    'feature_flags_billing_limit',
    'events_billing_limit',
]

// The rule changes check also reports changes that leave the rule serving, such as a new split, which don't explain
// missing exposures, so only these hand the cause over.
const RULE_CHANGE_CAUSE_SUBCODES: readonly (string | null)[] = ['rule_removed', 'rule_type_changed', 'flag_renamed']

function isCause({ code, subcode }: HealthPanelFinding): boolean {
    return code !== 'rule_changed_since_launch' || RULE_CHANGE_CAUSE_SUBCODES.includes(subcode)
}

export function zeroExposureCause(findings: HealthPanelFinding[] | null): HealthPanelFinding | null {
    for (const code of CAUSE_CODES) {
        // oxlint-disable-next-line react-doctor/js-index-maps
        const finding = findings?.find((candidate) => candidate.code === code && isCause(candidate))
        if (finding) {
            return finding
        }
    }
    return null
}

export function zeroExposureCauseLabel({ code, subcode, reason }: HealthPanelFinding): string {
    switch (code) {
        case 'exposure_criteria_cannot_match':
            return subcode === 'exposure_event_not_ingested'
                ? 'Exposure event not received'
                : "Exposure criteria can't match"
        case 'feature_flags_billing_limit':
            return 'Feature flags billing limit reached'
        case 'events_billing_limit':
            return 'Product analytics billing limit reached'
        case 'rule_changed_since_launch':
            return subcode === 'flag_renamed'
                ? 'Flag renamed'
                : subcode === 'rule_type_changed'
                  ? 'Rule type changed'
                  : 'Rule removed'
    }
    switch (subcode) {
        case 'flag_not_called':
            return 'Flag not called'
        case 'calls_not_counted':
            return reason === 'test_account_filter' ? 'Test account filter removes everyone' : 'Flag calls not counted'
        case 'custom_exposure_not_matched':
            return 'No event matches the exposure criteria'
        case 'exposure_event_not_ingested':
            return 'Exposure event not received'
        case 'experiment_paused':
            return 'Experiment paused'
        case 'flag_off':
            return 'Flag off'
        case 'sdk_without_rule_support':
            return 'No rule exposures from the SDKs'
        case 'rule_not_matched':
            return 'Rule answers no flag calls'
        case 'rule_paused':
            return 'Rule paused'
        case 'rule_assigns_no_variant':
            return 'Rule assigns no variant'
        default:
            return 'Cause unknown'
    }
}

function flagLastCalledAt(exposures: ExperimentExposureQueryResponse | null | undefined): string | null {
    const value = exposures?.health_checks?.find(({ key }) => key === 'zero_exposures')?.values?.flag_last_called_at
    return typeof value === 'string' ? value : null
}

export function zeroExposureCauseFact(
    { code, subcode, reason, evidence }: HealthPanelFinding,
    exposures: ExperimentExposureQueryResponse | null | undefined
): string | null {
    if (subcode === 'exposure_event_not_ingested' && typeof evidence.event === 'string') {
        return `Event "${evidence.event}"`
    }
    if (code !== 'zero_exposures') {
        return null
    }
    const lastCalledAt = flagLastCalledAt(exposures)
    if (subcode === 'flag_not_called') {
        // Without calls during the run, the latest call came before launch.
        return lastCalledAt ? `Last call ${dayjs(lastCalledAt).fromNow()}, before launch` : 'No call recorded'
    }
    if (subcode === 'calls_not_counted' && reason === 'test_account_filter') {
        const served = evidence.exposed_without_test_account_filter
        return typeof served === 'number' ? `${humanFriendlyNumber(served)} got a variant, all test accounts` : null
    }
    if (subcode === 'calls_not_counted' && lastCalledAt) {
        return `Last call ${dayjs(lastCalledAt).fromNow()}`
    }
    return null
}
