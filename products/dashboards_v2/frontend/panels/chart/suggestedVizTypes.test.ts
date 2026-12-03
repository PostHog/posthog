import type { DataFrame } from '../../query/queryTypes'
import { suggestedVizTypes } from './suggestedVizTypes'

const ALL = ['line', 'bar', 'area', 'metric', 'bar-list', 'pie', 'table', 'proportion', 'big-number', 'gauge', 'sankey']

const overTime: DataFrame[] = [
    {
        fields: [
            { name: 'time', type: 'time', values: [1, 2] },
            { name: 'count', type: 'number', values: [3, 4] },
        ],
    },
]
const byBrowser: DataFrame[] = [
    {
        fields: [
            { name: 'browser', type: 'string', values: ['Chrome', 'Safari'] },
            { name: 'count', type: 'number', values: [3, 4] },
        ],
    },
]
const total: DataFrame[] = [{ fields: [{ name: 'count', type: 'number', values: [7] }] }]

describe('suggestedVizTypes', () => {
    test.each([
        { name: 'data over time', frames: overTime, current: 'line', expected: ['line', 'bar', 'area', 'metric'] },
        { name: 'categories', frames: byBrowser, current: 'pie', expected: ['bar-list', 'pie', 'table', 'proportion'] },
        {
            name: 'one number',
            frames: total,
            current: 'big-number',
            expected: ['big-number', 'metric', 'gauge', 'table'],
        },
        { name: 'no data yet', frames: undefined, current: 'line', expected: ['line', 'bar', 'area', 'metric'] },
        {
            name: 'a current kind that does not suit the data',
            frames: overTime,
            current: 'sankey',
            expected: ['line', 'bar', 'area', 'sankey'],
        },
    ])('suggests for $name', ({ frames, current, expected }) => {
        expect(suggestedVizTypes(frames, current, ALL)).toEqual(expected)
    })

    test('leaves out kinds the host does not offer', () => {
        expect(suggestedVizTypes(overTime, 'line', ['line', 'metric'])).toEqual(['line', 'metric'])
    })
})
