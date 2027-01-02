import { type ChartConfig, chartRequests, chartSpec } from './chartSpec'
import { lineSpec } from './viz/line/lineSpec'
import { tableSpec } from './viz/table/tableSpec'

const range = { from: 'now-24h', to: 'now' }
const query = { language: 'hogql', query: 'SELECT 1' }

describe('chartSpec', () => {
    it.each([['timeOverride'], ['time']])('reads a range saved as `%s` as the chart’s own time filter', (key) => {
        const parsed = chartSpec([lineSpec]).configSchema.parse({ query, viz: { type: 'line' }, [key]: range })

        expect(parsed).toEqual({
            query,
            viz: { type: 'line', options: {} },
            filterOverrides: { values: [{ type: 'time', config: {}, value: range }] },
        })
    })

    it.each([[{}], [[null]]])('rejects a legacy range next to malformed overrides %j instead of throwing', (values) => {
        const result = chartSpec([lineSpec]).configSchema.safeParse({
            query,
            viz: { type: 'line' },
            time: range,
            filterOverrides: { values },
        })

        expect(result.success).toBe(false)
    })

    it.each([
        ['SQL text', { language: 'hogql', query: 'select 1' }, 'table'],
        [
            'a SQL insight',
            { language: 'query', query: { kind: 'DataVisualizationNode', source: { kind: 'HogQLQuery' } } },
            'table',
        ],
        ['a span aggregation', { language: 'query', query: { kind: 'TraceSpansAggregationQuery' } }, undefined],
        ['a retention query', { language: 'query', query: { kind: 'RetentionQuery' } }, undefined],
    ])('asks a table chart over %s for its format', (_, query, format) => {
        const config = { query, viz: { type: 'table' } } as ChartConfig
        expect(chartRequests(config, tableSpec, undefined, [])[0].format).toBe(format)
    })
})
