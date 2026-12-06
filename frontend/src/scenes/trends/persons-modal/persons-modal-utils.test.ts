import { BREAKDOWN_BASELINE_STRING_LABEL } from 'scenes/insights/utils'

import {
    BreakdownItem,
    FunnelsActorsQuery,
    InsightActorsQuery,
    InsightActorsQueryOptionsResponse,
    NodeKind,
} from '~/queries/schema/schema-general'

import {
    actorsQuerySelects,
    funnelBreakdownSelectValue,
    funnelStepBreakdownFromSelectValue,
} from './persons-modal-utils'

describe('persons modal funnel breakdown helpers', () => {
    const options: BreakdownItem[] = [
        { label: 'Baseline', value: BREAKDOWN_BASELINE_STRING_LABEL },
        { label: 'Chrome', value: 'Chrome' },
        { label: 'Chrome, Mac OS X', value: '["Chrome","Mac OS X"]' },
        { label: 'my cohort', value: 2 },
    ]

    describe('funnelStepBreakdownFromSelectValue', () => {
        it.each<[string | number | null, FunnelsActorsQuery['funnelStepBreakdown']]>([
            [BREAKDOWN_BASELINE_STRING_LABEL, null],
            [null, null],
            ['Chrome', 'Chrome'],
            [2, 2],
            ['["Chrome","Mac OS X"]', ['Chrome', 'Mac OS X']],
            ['[not json', '[not json'],
        ])('maps selection %p to funnelStepBreakdown %p', (selection, expected) => {
            expect(funnelStepBreakdownFromSelectValue(selection)).toEqual(expected)
        })
    })

    describe('funnelBreakdownSelectValue', () => {
        it.each<[FunnelsActorsQuery['funnelStepBreakdown'] | undefined, string | number | null]>([
            [null, BREAKDOWN_BASELINE_STRING_LABEL],
            [undefined, BREAKDOWN_BASELINE_STRING_LABEL],
            ['Chrome', 'Chrome'],
            [['Chrome'], 'Chrome'], // single-element arrays match their unwrapped option
            [['Chrome', 'Mac OS X'], '["Chrome","Mac OS X"]'],
            ['2', 2], // numeric/string drift between result values and option values
            ['Safari', null], // no matching option must not fall back to Baseline
        ])('maps funnelStepBreakdown %p to selection %p', (funnelStepBreakdown, expected) => {
            expect(funnelBreakdownSelectValue(funnelStepBreakdown, options)).toEqual(expected)
        })
    })

    describe('actorsQuerySelects', () => {
        const trendsQuery: InsightActorsQuery = {
            kind: NodeKind.InsightActorsQuery,
            source: { kind: NodeKind.TrendsQuery, series: [] },
            day: '2022-12-02',
            breakdown: ['US', 'Chrome'],
        }
        const funnelsQuery: FunnelsActorsQuery = {
            kind: NodeKind.FunnelsActorsQuery,
            source: { kind: NodeKind.FunnelsQuery, series: [] },
            funnelStep: 2,
        }
        const two = [
            { label: 'A', value: 'a' },
            { label: 'B', value: 'b' },
        ]

        it.each<[string, InsightActorsQuery | FunnelsActorsQuery, InsightActorsQueryOptionsResponse, string[]]>([
            ['trends hides single-option keys', trendsQuery, { day: two, status: [two[0]] }, ['day']],
            [
                'trends shows one select per multiple breakdown',
                trendsQuery,
                { breakdowns: [{ values: two }, { values: two }] },
                ['breakdowns_0', 'breakdowns_1'],
            ],
            ['funnels fix the step at click time', funnelsQuery, { day: two, compare: two }, ['compare']],
        ])('%s', (_, query, options, expectedKeys) => {
            expect(actorsQuerySelects(options, query, () => {}).map((select) => select.key)).toEqual(expectedKeys)
        })

        it('changes only its own index of a multiple breakdown', () => {
            const updates: Partial<InsightActorsQuery>[] = []
            const [, second] = actorsQuerySelects(
                { breakdowns: [{ values: two }, { values: two }] },
                trendsQuery,
                (update) => updates.push(update as Partial<InsightActorsQuery>)
            )
            second.onChange('Firefox')
            second.onChange(null)
            expect(updates).toEqual([{ breakdown: ['US', 'Firefox'] }])
        })

        it('defaults the funnel compare select to the current period', () => {
            const [compare] = actorsQuerySelects({ compare: two }, funnelsQuery, () => {})
            expect(compare.value).toEqual('current')
        })
    })
})
