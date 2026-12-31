import {
    BREAKDOWN_NULL_NUMERIC_LABEL,
    BREAKDOWN_NULL_STRING_LABEL,
    BREAKDOWN_OTHER_STRING_LABEL,
} from 'scenes/insights/utils'

import {
    Breakdown,
    ExperimentBreakdownResult,
    ExperimentMetricType,
    ExperimentMeanMetric,
    NodeKind,
} from '~/queries/schema/schema-general'
import { ExperimentMetricMathType } from '~/types'

import { getEmptyBreakdownHint } from './getEmptyBreakdownHint'

const property: Breakdown = { type: 'event', property: 'plan_tier' }
const metric = {
    kind: NodeKind.ExperimentMetric,
    metric_type: ExperimentMetricType.MEAN,
    source: { kind: NodeKind.EventsNode, event: '$pageview', math: ExperimentMetricMathType.TotalCount },
    breakdownFilter: { breakdowns: [property] },
} satisfies ExperimentMeanMetric
const noSamples = { number_of_samples: 0, sum: 0, sum_squares: 0 }
const baseline = { key: 'control', number_of_samples: 2, sum: 3, sum_squares: 5 }
const variant = { key: 'test', method: 'bayesian' as const, number_of_samples: 1, sum: 1, sum_squares: 1 }
const missing: ExperimentBreakdownResult = {
    breakdown_value: [BREAKDOWN_NULL_STRING_LABEL],
    baseline,
    variants: [variant],
}

describe('getEmptyBreakdownHint', () => {
    it.each([BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_NULL_NUMERIC_LABEL, ''])(
        'points to the exposure event for a lone empty group (%p)',
        (value) => {
            expect(getEmptyBreakdownHint(metric, [{ ...missing, breakdown_value: [value] }])).toBe(
                'Check that your exposure event includes this property.'
            )
        }
    )

    it('treats an omitted property type as an event property', () => {
        const breakdownFilter = { breakdowns: [{ property: 'plan_tier' }] }
        expect(getEmptyBreakdownHint({ ...metric, breakdownFilter }, [missing])).toContain('exposure event')
    })

    it.each(['exposure_config', 'activation_config'] as const)(
        'does not assume a single event for an action in %s',
        (key) => {
            const hint = getEmptyBreakdownHint(metric, [missing], { [key]: { kind: NodeKind.ActionsNode, id: 1 } })
            expect(hint).toBe('Try another event property.')
        }
    )

    it('stays quiet when a warehouse query determines exposure', () => {
        expect(
            getEmptyBreakdownHint(metric, [missing], {
                exposure_config: {
                    kind: NodeKind.ExperimentWarehouseNativeExposureConfig,
                    connection_id: 'x',
                    query: 'SELECT 1',
                    unit: { unit_type: 'customer', id_namespace: 'billing_customer_id' },
                },
            })
        ).toBeNull()
    })

    it('points to the activation event when it determines exposure', () => {
        expect(
            getEmptyBreakdownHint(metric, [missing], {
                activation_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: 'checked out',
                    properties: [],
                },
            })
        ).toBe('Check that your activation event includes this property.')
    })

    it('does not assume which event a funnel uses for attribution', () => {
        const hint = getEmptyBreakdownHint(
            { ...metric, metric_type: ExperimentMetricType.FUNNEL, series: [metric.source] },
            [missing]
        )
        expect(hint).toBe('Try another event property.')
    })

    it.each<[string, ExperimentBreakdownResult[]]>([
        ['a value', [{ ...missing, breakdown_value: ['Pro'] }]],
        ['zero', [{ ...missing, breakdown_value: [0] }]],
        ['Other', [{ ...missing, breakdown_value: [BREAKDOWN_OTHER_STRING_LABEL] }]],
        ['mixed values', [missing, { ...missing, breakdown_value: ['Pro'] }]],
        ['a multi-value group', [{ ...missing, breakdown_value: [BREAKDOWN_NULL_STRING_LABEL, 'Pro'] }]],
        ['no results', []],
        ['no variants', [{ ...missing, variants: [] }]],
        [
            'no exposures',
            [
                {
                    ...missing,
                    baseline: { ...baseline, ...noSamples },
                    variants: [{ ...variant, ...noSamples }],
                },
            ],
        ],
    ])('stays quiet for %s', (_, results) => {
        expect(getEmptyBreakdownHint(metric, results)).toBeNull()
    })

    it.each<[string, Breakdown[]]>([
        ['a person property', [{ type: 'person', property: 'plan_tier' }]],
        ['multiple dimensions', [property, { ...property, property: 'country' }]],
    ])('stays quiet for %s', (_, breakdowns) => {
        expect(getEmptyBreakdownHint({ ...metric, breakdownFilter: { breakdowns } }, [missing])).toBeNull()
    })
})
