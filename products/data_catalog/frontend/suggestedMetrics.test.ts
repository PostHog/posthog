import type { SuggestedMetricApi } from './generated/api.schemas'
import { suggestedMetricPrefill } from './suggestedMetrics'

function row(overrides: Partial<SuggestedMetricApi>): SuggestedMetricApi {
    return {
        key: 'digest',
        name: null,
        measure: 'measure c',
        description: '',
        sql: 'SELECT c',
        measures: 1,
        outcome: 'uncovered',
        matched_metric_id: null,
        people: 2,
        views: 0,
        built: 4,
        charts: [],
        other_charts: 0,
        surfaces: [],
        agents: null,
        complexity: 1,
        priority: 0,
        ...overrides,
    }
}

describe('suggestedMetrics', () => {
    it.each([
        [
            'a draft fills the whole form',
            row({
                name: 'user_signups',
                measure: null,
                description: 'Counts signups.',
                sql: 'SELECT count() FROM events',
            }),
            {
                display_name: 'User signups',
                name: 'user_signups',
                description: 'Counts signups.',
                sql: 'SELECT count() FROM events',
            },
        ],
        [
            'a camelCase name becomes words',
            row({ name: 'purchaseRevenue', measure: null }),
            { display_name: 'Purchase revenue', name: 'purchaseRevenue', description: '', sql: 'SELECT c' },
        ],
        [
            'a measure with no draft fills only the query',
            row({}),
            { display_name: '', name: '', description: '', sql: 'SELECT c' },
        ],
    ])('prefills the new metric form: %s', (_name, suggestion, expected) => {
        expect(suggestedMetricPrefill(suggestion)).toEqual(expected)
    })
})
