import { chartSpec } from './chartSpec'
import { lineSpec } from './viz/line/lineSpec'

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
})
