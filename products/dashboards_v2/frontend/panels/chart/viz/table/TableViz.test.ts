import type { DataFrame } from '../../../../query/queryTypes'
import { tableFromFrames } from './TableViz'

const DAYS = ['2026-11-01', '2026-11-02']
const daily = (extra: Partial<DataFrame>): DataFrame => ({
    ...extra,
    fields: [
        { name: 'day', type: 'time', values: DAYS },
        { name: 'signups', type: 'number', values: [3, 4] },
    ],
})

describe('tableFromFrames', () => {
    it.each([
        ['a SQL result keeps its own columns', daily({}), ['day', 'signups']],
        ['a named series is summed', daily({ name: 'Pageviews' }), ['Series', 'Total', '% of total']],
        ['a labelled series is summed', daily({ labels: { country: 'US' } }), ['Series', 'Total', '% of total']],
    ])('%s', (_name, frame, headers) => {
        expect(tableFromFrames([frame]).columns.map((column) => column.header)).toEqual(headers)
    })
})
