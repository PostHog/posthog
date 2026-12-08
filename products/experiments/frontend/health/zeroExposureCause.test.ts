import type { HealthPanelFinding } from './healthPanelFindings'
import { zeroExposureCause, zeroExposureCauseLabel } from './zeroExposureCause'

function finding(code: HealthPanelFinding['code'], subcode: string | null = null): HealthPanelFinding {
    return { code, subcode, reason: null, severity: 'warning', title: '', detail: '', evidence: {}, actions: [] }
}

describe('zeroExposureCause', () => {
    it.each<{ name: string; findings: HealthPanelFinding[]; label: string | null }>([
        {
            name: 'a removed rule is the cause when zero exposures hands over to the rule changes check',
            findings: [finding('no_metric'), finding('rule_changed_since_launch', 'rule_removed')],
            label: 'Rule removed',
        },
        {
            name: 'a renamed flag names the rename',
            findings: [finding('rule_changed_since_launch', 'flag_renamed')],
            label: 'Flag renamed',
        },
        {
            name: 'zero exposures goes first',
            findings: [finding('rule_changed_since_launch', 'split_changed'), finding('zero_exposures', 'rule_paused')],
            label: 'Rule paused',
        },
        {
            name: 'SDKs that send no rule exposures name it',
            findings: [finding('zero_exposures', 'sdk_without_rule_support')],
            label: 'No rule exposures from the SDKs',
        },
        {
            name: 'a rule changed to another type names the type change',
            findings: [finding('rule_changed_since_launch', 'rule_type_changed')],
            label: 'Rule type changed',
        },
        {
            name: 'a changed split leaves the rule serving, so it is no cause',
            findings: [finding('rule_changed_since_launch', 'split_changed')],
            label: null,
        },
        {
            name: 'a billing limit stays the cause next to a changed split',
            findings: [finding('rule_changed_since_launch', 'split_changed'), finding('feature_flags_billing_limit')],
            label: 'Feature flags billing limit reached',
        },
        { name: 'no cause finding', findings: [finding('no_metric')], label: null },
    ])('$name', ({ findings, label }) => {
        const cause = zeroExposureCause(findings)
        expect(cause && zeroExposureCauseLabel(cause)).toEqual(label)
    })
})
