import type { AEOPromptStatsApi } from '../generated/api.schemas'
import { EXAMPLE_PROMPT_STATS } from './contentAutopilotStoryFixtures'
import { promptConsensusMatrix, promptEngineRows, promptReportKpis, promptSentimentSummary } from './promptReport'

const day = (
    date: string,
    engine: string,
    counts: Partial<
        Pick<AEOPromptStatsApi['daily'][number], 'checks' | 'cited' | 'mentioned' | 'failed' | 'avg_position'>
    >
): AEOPromptStatsApi['daily'][number] => ({
    date,
    engine,
    checks: 1,
    cited: 0,
    mentioned: 0,
    failed: 0,
    avg_position: null,
    ...counts,
})

const stats = (daily: AEOPromptStatsApi['daily'], overrides: Partial<AEOPromptStatsApi> = {}): AEOPromptStatsApi => ({
    ...EXAMPLE_PROMPT_STATS,
    daily_from: '2026-09-01',
    daily_to: '2026-09-10',
    daily,
    ...overrides,
})

describe('promptReport', () => {
    describe('promptReportKpis', () => {
        it('pools the window and compares the latest answered day against it', () => {
            const kpis = promptReportKpis(
                stats([
                    day('2026-09-01', 'a', { checks: 3, cited: 3, mentioned: 3, avg_position: 1 }),
                    day('2026-09-01', 'b', { mentioned: 1 }),
                    day('2026-09-02', 'a', { failed: 1 }),
                    day('2026-09-05', 'a', {}),
                    day('2026-09-05', 'b', { cited: 1, mentioned: 1, avg_position: 5 }),
                    // The latest day only failed, so the day before it is the latest with an answer.
                    day('2026-09-10', 'a', { failed: 1 }),
                ])
            )

            expect(kpis).toEqual({
                answers: 6,
                days: 10,
                visibility: { average: 5 / 6, latest: 0.5, latestDate: '2026-09-05', delta: 0.5 - 5 / 6 },
                citation: { average: 4 / 6, latest: 0.5, latestDate: '2026-09-05', delta: 0.5 - 4 / 6 },
                position: { average: 2, latest: 5, latestDate: '2026-09-05' },
            })
        })

        it.each([
            ['no checks', []],
            ['only failed checks', [day('2026-09-03', 'a', { failed: 1 })]],
        ])('has no rates with %s', (_name, daily) => {
            const kpis = promptReportKpis(stats(daily))
            expect(kpis.answers).toBe(0)
            expect(kpis.visibility).toEqual({ average: null, latest: null, latestDate: null, delta: null })
            expect(kpis.citation).toEqual(kpis.visibility)
        })
    })

    it('counts each engine over the same days as the tiles, not over the whole history', () => {
        const report = stats(
            [
                day('2026-09-01', 'openai-web-search', { checks: 2, cited: 1, mentioned: 2, avg_position: 3 }),
                day('2026-09-02', 'claude-web-search', { checks: 2, failed: 1, mentioned: 1 }),
                day('2026-09-03', 'openai-web-search', { checks: 2, cited: 2, mentioned: 2, avg_position: 1 }),
                day('2026-09-04', 'exa-answer', { failed: 1 }),
            ],
            {
                engines: EXAMPLE_PROMPT_STATS.engines.map((engine) => ({
                    ...engine,
                    checks: engine.checks + 50,
                    mention_rate: 0.1,
                })),
            }
        )

        expect(promptEngineRows(report)).toEqual([
            {
                engine: 'claude-web-search',
                checks: 2,
                failed: 1,
                mention_rate: 1,
                citation_rate: 0,
                avg_position: null,
            },
            {
                engine: 'openai-web-search',
                checks: 4,
                failed: 0,
                mention_rate: 1,
                citation_rate: 0.75,
                avg_position: 5 / 3,
            },
        ])
        expect(promptEngineRows(report).reduce((sum, row) => sum + row.checks - row.failed, 0)).toBe(
            promptReportKpis(report).answers
        )
    })

    it('builds the consensus matrix in engine order and drops engines without answers', () => {
        const matrix = promptConsensusMatrix(
            stats([], {
                consensus: [
                    { engine: 'b', domain: 'x.example', checks_citing: 1, checks: 4 },
                    { engine: 'b', domain: 'y.example', checks_citing: 4, checks: 4 },
                    { engine: 'a', domain: 'x.example', checks_citing: 2, checks: 2 },
                    { engine: 'a', domain: 'y.example', checks_citing: 0, checks: 2 },
                    { engine: 'c', domain: 'x.example', checks_citing: 0, checks: 0 },
                ],
            }),
            ['a', 'b', 'c']
        )

        expect(matrix.domains).toEqual(['x.example', 'y.example'])
        expect(matrix.rows).toEqual([
            {
                engine: 'a',
                checks: 2,
                cells: [
                    { domain: 'x.example', checksCiting: 2, share: 1 },
                    { domain: 'y.example', checksCiting: 0, share: 0 },
                ],
            },
            {
                engine: 'b',
                checks: 4,
                cells: [
                    { domain: 'x.example', checksCiting: 1, share: 0.25 },
                    { domain: 'y.example', checksCiting: 4, share: 1 },
                ],
            },
        ])
    })

    it.each([
        [
            'some scored',
            [
                { engine: 'a', positive: 3, neutral: 1, negative: 0, unscored: 2 },
                { engine: 'b', positive: 0, neutral: 0, negative: 0, unscored: 5 },
            ],
            {
                positive: 3,
                neutral: 1,
                negative: 0,
                unscored: 7,
                scored: 4,
                byEngine: [{ engine: 'a', scored: 4, positive: 3, neutral: 1, negative: 0 }],
            },
        ],
        // Scoring off: mentions exist but nothing is scored, so the UI must not claim there are no mentions.
        [
            'mentions but nothing scored',
            [{ engine: 'a', positive: 0, neutral: 0, negative: 0, unscored: 4 }],
            { positive: 0, neutral: 0, negative: 0, unscored: 4, scored: 0, byEngine: [] },
        ],
    ])(
        'sums sentiment across engines with %s and lists only engines with scored answers',
        (_name, sentiment, expected) => {
            expect(promptSentimentSummary(stats([], { sentiment }), ['b', 'a'])).toEqual(expected)
        }
    )
})
