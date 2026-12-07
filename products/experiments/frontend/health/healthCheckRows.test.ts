import type { ExperimentHealthCheckResultApi } from '../generated/api.schemas'
import { healthChangedWhileExposed, healthCheckRowsTable, healthDetectableEffects } from './healthCheckRows'

const check = (
    key: ExperimentHealthCheckResultApi['key'],
    rows: ExperimentHealthCheckResultApi['rows']
): ExperimentHealthCheckResultApi => ({
    key,
    name: 'Check',
    description: 'Looks for something.',
    status: 'passed',
    reason: null,
    values: {},
    rule: null,
    rows,
    as_of: '2026-11-03T10:00:00Z',
})

const PRO = { properties: [{ key: 'plan', value: ['pro'], operator: 'exact', type: 'person' }] }
const TEAM = { properties: [{ key: 'plan', value: ['team'], operator: 'exact', type: 'person' }] }

const EXPOSURE_TIMINGS = [
    {
        name: 'a change before the first exposure moved nobody',
        row: { changed_at: '2026-10-19T07:05:00Z', before_exposure: true },
        effect: 'Saved before anyone was exposed, so it moved nobody',
        whileExposed: false,
    },
    {
        name: 'an unknown exposure answer says so',
        row: { changed_at: '2026-10-24T12:10:00Z', before_exposure: null },
        effect: "Couldn't tell whether anyone was exposed before it",
        whileExposed: true,
    },
    {
        name: 'a change after the first exposure says only that',
        row: { changed_at: '2026-10-24T12:10:00Z', before_exposure: false },
        effect: 'Saved after users were exposed',
        whileExposed: true,
    },
]

describe('healthCheckRows', () => {
    it.each(EXPOSURE_TIMINGS)('healthCheckRowsTable: $name', ({ row, effect }) => {
        const before = 'Set 1: 100%'
        const after = 'Set 1: 50%'
        const table = healthCheckRowsTable(
            check('release_conditions_changed_mid_run', [{ ...row, before, after }]),
            'users'
        )

        expect(table?.rows.map(({ cells }) => cells)).toEqual([
            {
                saved: { time: row.changed_at },
                before: { text: before },
                after: { text: after },
                effect: { text: effect },
            },
        ])
    })

    it.each(EXPOSURE_TIMINGS)('healthChangedWhileExposed: $name', ({ row, whileExposed }) => {
        expect(healthChangedWhileExposed(check('split_changed_mid_run', [row]))).toEqual(whileExposed)
    })

    it.each([
        {
            name: 'carries the conditions as saved for the diff',
            filters: { before_filters: { groups: [PRO], aggregation_group_type_index: null } },
            expanded: true,
        },
        {
            name: 'expands to nothing when they were too large to send',
            filters: { before_filters: null },
            expanded: false,
        },
    ])('healthCheckRowsTable: a release condition change $name', ({ filters, expanded }) => {
        const after = { groups: [TEAM], aggregation_group_type_index: null }
        const changedAt = '2026-10-24T12:10:00Z'
        const table = healthCheckRowsTable(
            check('release_conditions_changed_mid_run', [
                {
                    changed_at: changedAt,
                    before: 'Set 1: 100%, filters on plan',
                    after: 'Set 1: 100%, filters on plan',
                    before_exposure: false,
                    after_filters: after,
                    ...filters,
                },
            ]),
            'users'
        )

        expect(table?.rows[0].conditionsChange).toEqual(
            expanded ? { changedAt, before: filters.before_filters, after } : undefined
        )
    })

    it('healthCheckRowsTable: a bucketing change names its setting', () => {
        const table = healthCheckRowsTable(
            check('bucketing_changed_mid_run', [
                {
                    changed_at: '2026-10-24T12:10:00Z',
                    changed_setting: 'Match by',
                    before: 'user ID',
                    after: 'device ID',
                    before_exposure: false,
                },
            ]),
            'users'
        )

        expect(table?.columns.map(({ title }) => title)).toEqual(['Saved', 'Setting', 'Before', 'After', 'Effect'])
        expect(table?.rows[0].cells.setting).toEqual({ text: 'Match by' })
    })

    it('healthCheckRowsTable: a metric event without a record reads as unknown', () => {
        const metric = { metric_name: 'Checkout', metric_role: 'primary', ratio_side: null }
        const table = healthCheckRowsTable(
            check('metric_event_not_ingested', [
                { ...metric, event: 'cart', event_received: true },
                { ...metric, event: 'pay', event_received: false },
                { ...metric, event: 'refund', event_received: null },
            ]),
            'users'
        )

        expect(table?.rows.map(({ cells: { metric, event, received } }) => [metric, event, received])).toEqual([
            [{ text: 'Checkout (primary)' }, { text: 'cart' }, { text: 'Yes' }],
            [{ text: 'Checkout (primary)' }, { text: 'pay' }, { text: 'No' }],
            [{ text: 'Checkout (primary)' }, { text: 'refund' }, { text: 'Unknown' }],
        ])
    })

    it('healthCheckRowsTable: a difference carries its sign', () => {
        const table = healthCheckRowsTable(
            check('early_significance', [
                {
                    variant: 'test',
                    difference_percentage: 14.2,
                    detectable_difference_percentage: 9.8,
                    significant: true,
                },
                {
                    variant: 'test-2',
                    difference_percentage: -3.1,
                    detectable_difference_percentage: 9.9,
                    significant: false,
                },
            ]),
            'users'
        )

        expect(table?.rows.map(({ cells }) => [cells.difference, cells.significant])).toEqual([
            [{ text: '+14.2%' }, { text: 'Yes' }],
            [{ text: '-3.1%' }, { text: 'No' }],
        ])
    })

    it('healthCheckRowsTable: the pre-exposure difference shows what CUPED moved', () => {
        const table = healthCheckRowsTable(
            check('pre_exposure_difference', [
                {
                    variant: 'test',
                    pre_exposure_difference_percentage: 30,
                    pre_exposure_p_value: 2.1e-11,
                    cuped_shift_percentage: -12.3,
                },
                {
                    variant: 'test-2',
                    pre_exposure_difference_percentage: -0.4,
                    pre_exposure_p_value: 0.62,
                    cuped_shift_percentage: null,
                },
            ]),
            'users'
        )

        expect(table?.rows.map(({ cells }) => [cells.difference, cells.p_value, cells.cuped_shift])).toEqual([
            [{ text: '+30%' }, { text: '2.1e-11' }, { text: '-12.3 points' }],
            [{ text: '-0.4%' }, { text: '0.62' }, { text: '' }],
        ])
    })

    it('healthDetectableEffects: only significant variants, on one scale', () => {
        const effects = healthDetectableEffects(
            check('early_significance', [
                {
                    variant: 'test',
                    difference_percentage: 14.2,
                    detectable_difference_percentage: 9.8,
                    significant: true,
                },
                {
                    variant: 'test-2',
                    difference_percentage: -21,
                    detectable_difference_percentage: 10.4,
                    significant: true,
                },
                {
                    variant: 'test-3',
                    difference_percentage: 40,
                    detectable_difference_percentage: 9.9,
                    significant: false,
                },
            ])
        )

        expect(effects).toEqual([
            { variant: 'test', difference: 14.2, detectable: 9.8, scaleMax: 30 },
            { variant: 'test-2', difference: -21, detectable: 10.4, scaleMax: 30 },
        ])
    })
})
