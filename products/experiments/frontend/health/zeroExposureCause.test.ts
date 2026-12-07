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
            name: 'an SDK without rule support names it',
            findings: [finding('zero_exposures', 'sdk_without_rule_support')],
            label: 'SDKs without rule support',
        },
        { name: 'no cause finding', findings: [finding('no_metric')], label: null },
    ])('$name', ({ findings, label }) => {
        const cause = zeroExposureCause(findings)
        expect(cause && zeroExposureCauseLabel(cause)).toEqual(label)
    })
})
