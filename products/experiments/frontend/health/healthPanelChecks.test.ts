import {
    type ExperimentExposureHealthFinding,
    type ExperimentExposureQueryResponse,
    NodeKind,
} from '~/queries/schema/schema-general'

import type { ExperimentHealthApi, ExperimentHealthCheckResultApi } from '../generated/api.schemas'
import {
    type ExposureChecksState,
    type HealthChipState,
    exposureChecksState,
    healthChipState,
    healthOverviewVerdict,
    healthPanelChecks,
    isHealthCheckOutOfDate,
    listedHealthChecks,
} from './healthPanelChecks'
import { type HealthPanelFinding, RESULTS_QUESTIONED_REASON } from './healthPanelFindings'

const check = (
    key: ExperimentHealthCheckResultApi['key'],
    status: ExperimentHealthCheckResultApi['status']
): ExperimentHealthCheckResultApi => ({
    key,
    name: key,
    description: '',
    status,
    reason: null,
    values: {},
    rule: null,
    rows: [],
    as_of: '2026-11-03T10:00:00Z',
})

const finding = (severity: HealthPanelFinding['severity']): HealthPanelFinding => ({
    code: 'no_metric',
    subcode: null,
    reason: null,
    severity,
    title: 'No metrics defined',
    detail: '',
    evidence: {},
    actions: [],
})

const EXPOSURES = {
    kind: NodeKind.ExperimentExposureQuery,
    timeseries: [],
    total_exposures: { control: 600, test: 400 },
    date_range: { date_from: '2026-10-01', date_to: '2026-10-02' },
    health_findings: [],
    health_checks: [
        { key: 'zero_exposures', name: 'Exposures not received since launch', status: 'passed', reason: null },
        { key: 'srm', name: 'Split of users across variants', status: 'finding', reason: null },
    ],
} satisfies ExperimentExposureQueryResponse

const EXPOSURES_WITHOUT_CHECKS = { ...EXPOSURES, health_checks: undefined }

const SRM_FINDING: ExperimentExposureHealthFinding = {
    code: 'srm',
    subcode: null,
    reason: null,
    severity: 'warning',
    title: 'Users are not split across variants as configured',
    detail: '',
    evidence: {},
    actions: [],
    diagnostic_ref: null,
}

describe('healthPanelChecks', () => {
    test.each<{ name: string; isExperimentDraft: boolean; expected: string[] }>([
        {
            name: 'the checks of the exposure answer join those of the experiment read, problems first',
            isExperimentDraft: false,
            expected: ['srm:finding', 'split_changed_mid_run:not_checked', 'no_metric:passed', 'zero_exposures:passed'],
        },
        {
            name: 'a draft lists no exposure check that a reset left in the page',
            isExperimentDraft: true,
            expected: ['split_changed_mid_run:not_checked', 'no_metric:passed'],
        },
    ])('$name', ({ isExperimentDraft, expected }) => {
        // The flag history check is left out: its note and the checks it serves report when it can't read the history.
        const health = {
            findings: [],
            checks: [
                check('no_metric', 'passed'),
                check('split_changed_mid_run', 'not_checked'),
                check('flag_history', 'passed'),
            ],
        }
        expect(
            healthPanelChecks(health, EXPOSURES, isExperimentDraft)?.map(({ key, status }) => `${key}:${status}`)
        ).toEqual(expected)
    })

    test.each<{
        name: string
        key: 'result_ready' | 'secondary_significance'
        exposureFinding: ExperimentExposureHealthFinding
        expected: string
    }>([
        {
            name: 'the result check steps aside for a bias warning of the exposure answer',
            key: 'result_ready',
            exposureFinding: { ...SRM_FINDING, severity: 'warning' },
            expected: `not_applicable:${RESULTS_QUESTIONED_REASON}`,
        },
        {
            name: 'the secondary significance check steps aside for a bias warning of the exposure answer',
            key: 'secondary_significance',
            exposureFinding: { ...SRM_FINDING, severity: 'warning' },
            expected: `not_applicable:${RESULTS_QUESTIONED_REASON}`,
        },
        {
            name: 'the result check keeps its finding next to a small sample ratio mismatch',
            key: 'result_ready',
            exposureFinding: { ...SRM_FINDING, severity: 'info' },
            expected: 'finding:null',
        },
    ])('$name', ({ key, exposureFinding, expected }) => {
        const health = { findings: [], checks: [check(key, 'finding')] }
        const exposures = { ...EXPOSURES, health_findings: [exposureFinding] }

        const resultCheck = healthPanelChecks(health, exposures, false)?.find((panelCheck) => panelCheck.key === key)
        expect(`${resultCheck?.status}:${resultCheck?.reason}`).toEqual(expected)
    })

    it('lists the exposure checks when the health response has no checks', () => {
        const healthWithoutChecks = { findings: [] } as unknown as ExperimentHealthApi

        expect(healthPanelChecks(healthWithoutChecks, EXPOSURES, false)?.map(({ key }) => key)).toEqual([
            'srm',
            'zero_exposures',
        ])
    })

    test.each<{
        name: string
        isLaunched: boolean
        exposures: ExperimentExposureQueryResponse | null
        loading: boolean
        expected: ExposureChecksState
    }>([
        {
            name: 'a draft has no exposure checks',
            isLaunched: false,
            exposures: null,
            loading: false,
            expected: 'not_launched',
        },
        {
            name: 'an answer with checks is ready while it reloads',
            isLaunched: true,
            exposures: EXPOSURES,
            loading: true,
            expected: 'ready',
        },
        { name: 'the first load is pending', isLaunched: true, exposures: null, loading: true, expected: 'pending' },
        {
            name: 'a failed load misses the checks',
            isLaunched: true,
            exposures: null,
            loading: false,
            expected: 'missing',
        },
        {
            name: 'an answer cached before the checks misses them',
            isLaunched: true,
            exposures: EXPOSURES_WITHOUT_CHECKS,
            loading: false,
            expected: 'missing',
        },
    ])('$name', ({ isLaunched, exposures, loading, expected }) => {
        expect(exposureChecksState(isLaunched, exposures, loading)).toEqual(expected)
    })

    test.each<{
        name: string
        findings: HealthPanelFinding[] | null
        expected: HealthChipState
    }>([
        { name: 'no chip without server findings', findings: null, expected: { kind: 'hidden' } },
        {
            name: 'issues count no info finding',
            findings: [finding('critical'), finding('warning'), finding('info')],
            expected: { kind: 'issues', count: 2, hasCritical: true },
        },
        { name: 'no chip for notes alone', findings: [finding('info')], expected: { kind: 'hidden' } },
    ])('$name', ({ findings, expected }) => {
        expect(healthChipState(findings)).toEqual(expected)
    })

    test.each<{ name: string; asOf: string; staleBefore: string; expected: boolean }>([
        {
            name: 'data that ends before the cutoff is out of date',
            asOf: '2026-11-02T16:00:00Z',
            staleBefore: '2026-11-03T00:00:00Z',
            expected: true,
        },
        {
            name: 'data that ends at the cutoff is not',
            asOf: '2026-11-03T00:00:00Z',
            staleBefore: '2026-11-03T00:00:00Z',
            expected: false,
        },
    ])('$name', ({ asOf, staleBefore, expected }) => {
        expect(isHealthCheckOutOfDate({ ...check('srm', 'passed'), as_of: asOf }, staleBefore)).toBe(expected)
    })

    it.each([
        { name: 'an issue', findings: [finding('warning')], statuses: ['passed'], expected: 'issues' },
        { name: 'a note and a passed check', findings: [finding('info')], statuses: ['passed'], expected: 'no_issues' },
        {
            name: 'no check that could run, as on a feature flag rule',
            findings: [],
            statuses: ['not_checked', 'not_checked'],
            expected: 'not_checked',
        },
    ] as const)('says the overview verdict for $name', ({ findings, statuses, expected }) => {
        const checks = statuses.map((status, index) => check(index === 0 ? 'srm' : 'no_metric', status))
        expect(healthOverviewVerdict([...findings], listedHealthChecks(checks))).toEqual(expected)
    })
})
