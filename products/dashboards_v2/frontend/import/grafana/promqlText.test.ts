import fs from 'fs'
import path from 'path'

import { AGGREGATORS, KEYWORDS, promqlMetrics } from './promqlText'

const GOLDEN_PATH = path.resolve(__dirname, '../../../../metrics/backend/tests/fixtures/promql_text_golden.json')
const golden: { aggregators: string[]; keywords: string[]; cases: { query: string; metrics: string[] }[] } = JSON.parse(
    fs.readFileSync(GOLDEN_PATH, 'utf8')
)

describe('promqlText', () => {
    test.each(golden.cases)('promqlMetrics($query)', ({ query, metrics }) => {
        expect(promqlMetrics(query)).toEqual(metrics)
    })

    test('reserved words match the golden file', () => {
        expect([...AGGREGATORS].sort()).toEqual(golden.aggregators)
        expect([...KEYWORDS].sort()).toEqual(golden.keywords)
    })
})
