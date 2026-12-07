import type { TraceNodeStatsApi } from '../../frontend/generated/api.schemas'
import { compactStatParts, formatCostUsd, formatLatencyMs, formatTokenCounts, statParts } from './traceFormat'

// The same cases as the web page's formatStats.test.ts and formatCost.test.ts, so the copies print the same strings.
describe('traceFormat', () => {
    it.each([
        [420, '420ms'],
        [1840, '1.84s'],
        [999.6, '1s'],
        [59_996, '1m'],
        [754_000, '12m 34s'],
    ])('formats latency %p as %p', (ms, expected) => {
        expect(formatLatencyMs(ms)).toBe(expected)
    })

    it.each([
        [0, '$0'],
        [0.0004, '<$0.001'],
        [0.004, '$0.004'],
        [0.0021, '$0.0021'],
        [0.5, '$0.50'],
        [0.999, '$0.999'],
        [1.5, '$1.50'],
    ])('formats cost %p as %p', (cost, expected) => {
        expect(formatCostUsd(cost)).toBe(expected)
    })

    it.each([
        [2180, 266, '2,180 in · 266 out'],
        [128, null, '128 in'],
        [null, null, null],
    ])('formats %p input and %p output tokens as %p', (inputTokens, outputTokens, expected) => {
        expect(formatTokenCounts(inputTokens, outputTokens)).toBe(expected)
    })

    const unknownStats: TraceNodeStatsApi = {
        costUsd: null,
        inputTokens: null,
        outputTokens: null,
        cacheReadTokens: null,
        cacheWriteTokens: null,
        latencyMs: null,
    }

    it.each<[string, Partial<TraceNodeStatsApi>, string[]]>([
        ['latency only', { latencyMs: 90 }, ['90ms']],
        [
            'zero cost with cache reads and writes',
            { costUsd: 0, inputTokens: 10, outputTokens: 5, cacheReadTokens: 8, cacheWriteTokens: 3 },
            ['$0', '10 in · 5 out', '8 cache read', '3 cache write'],
        ],
    ])('statParts omits unknown stats for %s', (_label, stats, expected) => {
        expect(statParts({ ...unknownStats, ...stats }).map((part) => part.text)).toEqual(expected)
    })

    it.each<[string, Partial<TraceNodeStatsApi>, string[]]>([
        ['both token sides', { inputTokens: 10, outputTokens: 5, cacheReadTokens: 8 }, ['15 tok']],
        ['only output tokens', { outputTokens: 5, latencyMs: 420 }, ['420ms', '5 tok']],
        ['nothing known', {}, []],
    ])('compactStatParts with %s', (_label, stats, expected) => {
        expect(compactStatParts({ ...unknownStats, ...stats }).map((part) => part.text)).toEqual(expected)
    })
})
