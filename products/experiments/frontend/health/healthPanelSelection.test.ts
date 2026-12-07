import type { HealthPanelFinding } from './healthPanelFindings'
import { resolveHealthPanelSelection } from './healthPanelSelection'

const ISSUE: HealthPanelFinding = {
    code: 'srm',
    subcode: null,
    reason: null,
    severity: 'warning',
    title: 'Users are not split as configured',
    detail: '',
    evidence: {},
    actions: [],
}

const SECOND_ISSUE: HealthPanelFinding = { ...ISSUE, code: 'no_metric', title: 'No primary metric' }

const NOTE: HealthPanelFinding = { ...ISSUE, code: 'stale_experiment', severity: 'info', title: 'Running for long' }

describe('resolveHealthPanelSelection', () => {
    it.each([
        {
            name: 'opens the most severe issue without a pick, not a note listed before it',
            picked: null,
            findings: [NOTE, ISSUE, SECOND_ISSUE],
            expected: 'srm:',
        },
        {
            name: 'opens the overview without a pick when only notes exist',
            picked: null,
            findings: [NOTE],
            expected: 'overview',
        },
        {
            name: 'keeps the issue that the reader picked',
            picked: { kind: 'finding', key: 'no_metric:' },
            findings: [ISSUE, SECOND_ISSUE],
            expected: 'no_metric:',
        },
        {
            name: 'falls back to the top issue when the picked issue is gone',
            picked: { kind: 'finding', key: 'zero_exposures:' },
            findings: [ISSUE],
            expected: 'srm:',
        },
        {
            name: 'keeps the setup that the reader picked',
            picked: { kind: 'setup' },
            findings: [ISSUE],
            expected: 'setup',
        },
        {
            name: 'keeps the overview that the reader picked over the top issue',
            picked: { kind: 'overview' },
            findings: [ISSUE],
            expected: 'overview',
        },
    ] as const)('$name', ({ picked, findings, expected }) => {
        const selection = resolveHealthPanelSelection(picked, [...findings], [])
        expect(selection.kind === 'finding' ? selection.key : selection.kind).toEqual(expected)
    })
})
