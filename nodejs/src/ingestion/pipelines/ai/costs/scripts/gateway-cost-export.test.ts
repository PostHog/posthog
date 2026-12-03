import offlineExport from './fixtures/catalog-costs-export-offline-2026-11-12.json'
import exportFixture from './fixtures/catalog-costs-export.json'
import bookOnlyRows from './fixtures/llm-costs-book-only-2026-11-12.json'
import {
    COST_EXPORT_BASE_URL_ENV,
    COVERAGE_DIFF_ROW_LIMIT,
    COVERAGE_HEADING,
    COVERAGE_LIST_LIMIT,
    type ExportFetcher,
    type ExportedModelRow,
    compareCoverage,
    costExportUrl,
    droppedRowChange,
    fetchCostExport,
    parseCostExport,
    renderCoverageReport,
} from './gateway-cost-export'

const URL = 'https://gateway.example.com/v1/catalog/costs'

const respond =
    (status: number, body: unknown): ExportFetcher =>
    () =>
        Promise.resolve({ status, json: () => Promise.resolve(body) } as Response)

const row = (model: string, cost: Record<string, Record<string, number>>): ExportedModelRow => ({
    model,
    cost: cost as unknown as ExportedModelRow['cost'],
})

describe('costExportUrl()', () => {
    beforeEach(() => {
        delete process.env[COST_EXPORT_BASE_URL_ENV]
    })

    afterEach(() => {
        delete process.env[COST_EXPORT_BASE_URL_ENV]
    })

    it('defaults to the US gateway', () => {
        expect(costExportUrl()).toBe('https://ai-gateway.us.posthog.com/v1/catalog/costs')
    })

    it('reads the base URL from the env var and drops a trailing slash', () => {
        process.env[COST_EXPORT_BASE_URL_ENV] = 'https://gateway.example.com/'
        expect(costExportUrl()).toBe(URL)
    })
})

describe('parseCostExport()', () => {
    it('reads every fixture row and drops served', () => {
        const rows = parseCostExport(exportFixture)
        expect(rows).toHaveLength(exportFixture.data.length)
        expect(rows.every((parsed) => !('served' in parsed))).toBe(true)
        expect(rows[0].cost.anthropic.prompt_token).toBe(0.000003)
    })

    it('keeps long-context rates, provenance and single_source', () => {
        const rows = parseCostExport(exportFixture)
        const gemini = rows.find((parsed) => parsed.model === 'google/gemini-3-pro')!
        expect(gemini.cost.default.long_context_threshold).toBe(200000)
        expect(gemini.provenance).toBe('curated')
        expect(gemini.single_source).toBeUndefined()
        expect(rows.find((parsed) => parsed.model === 'deepseek/deepseek-v4')!.single_source).toBe(true)
    })

    it('accepts a zero completion rate and host tier keys', () => {
        const rows = parseCostExport(exportFixture)
        expect(rows.find((parsed) => parsed.model === 'openai/text-embedding-3-small')!.cost.openai).toStrictEqual({
            prompt_token: 2e-8,
            completion_token: 0,
        })
        expect(Object.keys(rows.find((parsed) => parsed.model === 'deepseek/deepseek-v4')!.cost)).toStrictEqual([
            'default',
            'deepseek',
            'fireworks-ai',
            'openrouter',
            'togetherai',
        ])
    })

    it('omits single_source when it is false', () => {
        const [parsed] = parseCostExport({
            data: [{ model: 'a/b', single_source: false, cost: { default: { prompt_token: 1, completion_token: 0 } } }],
        })
        expect('single_source' in parsed).toBe(false)
    })

    it.each([
        ['a non-object body', [], 'body must be a JSON object'],
        ['a missing data array', { data: {} }, 'data must be an array'],
        ['a row without a model', { data: [{ cost: {} }] }, 'data[0].model must be a non-empty string'],
        [
            'a duplicate model',
            {
                data: [
                    { model: 'a/b', cost: { default: { prompt_token: 1, completion_token: 1 } } },
                    { model: 'A/B', cost: { default: { prompt_token: 1, completion_token: 1 } } },
                ],
            },
            'data[1].model "A/B" appears more than once',
        ],
        ['a row without default', { data: [{ model: 'a/b', cost: {} }] }, 'data[0].cost.default is required'],
        [
            'a missing required rate',
            { data: [{ model: 'a/b', cost: { default: { prompt_token: 1 } } }] },
            'data[0].cost.default.completion_token is required',
        ],
        [
            'a string rate',
            { data: [{ model: 'a/b', cost: { default: { prompt_token: '1', completion_token: 1 } } }] },
            'data[0].cost.default.prompt_token must be a non-negative number, got "1"',
        ],
        [
            'a negative rate',
            { data: [{ model: 'a/b', cost: { default: { prompt_token: -1, completion_token: 1 } } }] },
            'data[0].cost.default.prompt_token must be a non-negative number, got -1',
        ],
        [
            'a fractional long_context_threshold',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: { default: { prompt_token: 1, completion_token: 1, long_context_threshold: 1.5 } },
                    },
                ],
            },
            'data[0].cost.default.long_context_threshold must be an integer, got 1.5',
        ],
        [
            'an unknown provenance',
            {
                data: [
                    {
                        model: 'a/b',
                        provenance: 'openrouter',
                        cost: { default: { prompt_token: 1, completion_token: 1 } },
                    },
                ],
            },
            'data[0].provenance must be one of feed, curated, manual, got "openrouter"',
        ],
        [
            'a non-boolean single_source',
            {
                data: [
                    { model: 'a/b', single_source: 'yes', cost: { default: { prompt_token: 1, completion_token: 1 } } },
                ],
            },
            'data[0].single_source must be a boolean, got "yes"',
        ],
        [
            'a field name that is not snake_case',
            { data: [{ model: 'a/b', cost: { default: { prompt_token: 1, completion_token: 1, 'x|`y`': 1 } } }] },
            'data[0].cost.default field must be a ModelCost field, got "x|`y`"',
        ],
        [
            'an inherited object key as a field',
            { data: [{ model: 'a/b', cost: { default: { prompt_token: 1, completion_token: 1, constructor: 1 } } }] },
            'data[0].cost.default field must be a ModelCost field, got "constructor"',
        ],
        [
            'a snake_case field outside ModelCost',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: { default: { prompt_token: 1, completion_token: 1, long_context_output_token: 1 } },
                    },
                ],
            },
            'data[0].cost.default field must be a ModelCost field, got "long_context_output_token"',
        ],
        [
            'a long-context rate without a threshold',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: { default: { prompt_token: 1, completion_token: 1, long_context_cache_read_token: 1 } },
                    },
                ],
            },
            'data[0].cost.default.long_context_cache_read_token requires long_context_threshold',
        ],
        [
            'a zero long_context_threshold',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: {
                            default: {
                                prompt_token: 1,
                                completion_token: 1,
                                long_context_threshold: 0,
                                long_context_prompt_token: 2,
                                long_context_completion_token: 2,
                            },
                        },
                    },
                ],
            },
            'data[0].cost.default.long_context_threshold must be positive, got 0',
        ],
        [
            'a threshold without a long completion rate',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: {
                            default: {
                                prompt_token: 1,
                                completion_token: 1,
                                long_context_threshold: 200000,
                                long_context_prompt_token: 2,
                            },
                        },
                    },
                ],
            },
            'data[0].cost.default.long_context_completion_token must be positive when long_context_threshold is set, got undefined',
        ],
        [
            'a threshold with a zero long prompt rate',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: {
                            default: {
                                prompt_token: 1,
                                completion_token: 1,
                                long_context_threshold: 200000,
                                long_context_prompt_token: 0,
                                long_context_completion_token: 2,
                            },
                        },
                    },
                ],
            },
            'data[0].cost.default.long_context_prompt_token must be positive when long_context_threshold is set, got 0',
        ],
        [
            'a key that cannot be a string literal',
            {
                data: [
                    {
                        model: 'a/b',
                        cost: {
                            default: { prompt_token: 1, completion_token: 1 },
                            "x'y": { prompt_token: 1, completion_token: 1 },
                        },
                    },
                ],
            },
            'data[0].cost key must match',
        ],
    ])('rejects %s', (_label, body, message) => {
        expect(() => parseCostExport(body)).toThrow(message)
    })
})

describe('fetchCostExport()', () => {
    it('returns the parsed rows on a 200', async () => {
        const rows = await fetchCostExport(URL, respond(200, exportFixture))
        expect(rows.map((parsed) => parsed.model)).toContain('openai/gpt-5.5')
    })

    it('passes a timeout signal to the fetcher and refuses redirects', async () => {
        const fetcher = jest.fn(respond(200, exportFixture))
        await fetchCostExport(URL, fetcher)
        expect(fetcher).toHaveBeenCalledWith(URL, { signal: expect.any(AbortSignal), redirect: 'error' })
        expect(fetcher.mock.calls[0][1].signal.aborted).toBe(false)
    })

    it.each([404, 503])('rejects a %i with the URL and status', async (status) => {
        await expect(fetchCostExport(URL, respond(status, {}))).rejects.toThrow(
            `GET ${URL} returned ${status}; expected 200`
        )
    })

    it('rejects a transport failure', async () => {
        await expect(fetchCostExport(URL, () => Promise.reject(new Error('socket hang up')))).rejects.toThrow(
            `GET ${URL} failed: socket hang up`
        )
    })

    it('rejects a body that is not JSON', async () => {
        const fetcher: ExportFetcher = () =>
            Promise.resolve({ status: 200, json: () => Promise.reject(new Error('bad json')) } as Response)
        const error = await fetchCostExport(URL, fetcher).catch((caught: Error) => caught)
        expect((error as Error).message).toBe(`GET ${URL} body is not JSON`)
    })

    it.each(['__proto__', 'constructor', 'CONSTRUCTOR'])('rejects the model id %s', (model) => {
        const body = { data: [{ model, cost: { default: { prompt_token: 1, completion_token: 1 } } }] }
        expect(() => parseCostExport(body)).toThrow(`data[0].model must not name an Object.prototype member`)
    })

    it('rejects a malformed body', async () => {
        await expect(fetchCostExport(URL, respond(200, { data: null }))).rejects.toThrow(
            `GET ${URL} body is malformed: data must be an array`
        )
    })
})

describe('compareCoverage()', () => {
    const book = [
        row('a/shared', {
            default: { prompt_token: 0.000001, completion_token: 0.000002 },
            openai: { prompt_token: 0.000001, completion_token: 0.000002, cache_read_token: 1e-7 },
            'only-book-key': { prompt_token: 1, completion_token: 1 },
        }),
        row('a/book-only', { default: { prompt_token: 1, completion_token: 1 } }),
    ]
    const exported = [
        row('A/Shared', {
            default: { prompt_token: 0.0000011, completion_token: 0.000002 },
            openai: { prompt_token: 0.000001, completion_token: 0.000002 + 1e-18, web_search: 0.01 },
        }),
        row('a/export-only', { default: { prompt_token: 1, completion_token: 1 } }),
    ]

    it('splits rows by which side carries them, matching model ids case-insensitively', () => {
        const report = compareCoverage(book, exported)
        expect(report).toMatchObject({
            bookRows: 2,
            exportRows: 2,
            sharedRows: 1,
            onlyInBook: ['a/book-only'],
            onlyInExport: ['a/export-only'],
        })
    })

    it('compares only keys present on both sides', () => {
        expect(compareCoverage(book, exported).sharedPairs).toBe(2)
    })

    it('counts provider keys missing from one side of a shared row', () => {
        const report = compareCoverage(
            [
                ...book,
                row('a/second', {
                    default: { prompt_token: 1, completion_token: 1 },
                    'only-book-key': { prompt_token: 1, completion_token: 1 },
                    'google-vertex-europe': { prompt_token: 1, completion_token: 1 },
                }),
            ],
            [
                ...exported,
                row('a/second', {
                    default: { prompt_token: 1, completion_token: 1 },
                    'anthropic-priority': { prompt_token: 2, completion_token: 2 },
                }),
            ]
        )
        expect(report.keysOnlyInBook).toStrictEqual([
            { key: 'only-book-key', rows: 2, aboveDefault: 1 },
            { key: 'google-vertex-europe', rows: 1, aboveDefault: 0 },
        ])
        expect(report.keysOnlyInExport).toStrictEqual([{ key: 'anthropic-priority', rows: 1, aboveDefault: 1 }])
    })

    it('ranks keys priced above default before keys on more rows', () => {
        const base = { prompt_token: 1, completion_token: 1 }
        const book = [1, 2, 3].map((n) =>
            row(`m/${n}`, {
                default: base,
                'cheap-region': base,
                ...(n === 1 && { 'anthropic-fast': { prompt_token: 2, completion_token: 2 } }),
            })
        )
        const exported = [1, 2, 3].map((n) => row(`m/${n}`, { default: base }))
        expect(compareCoverage(book, exported).keysOnlyInBook).toStrictEqual([
            { key: 'anthropic-fast', rows: 1, aboveDefault: 1 },
            { key: 'cheap-region', rows: 3, aboveDefault: 0 },
        ])
    })

    it('does not count keys of rows on one side only', () => {
        const report = compareCoverage(book, exported)
        expect(report.keysOnlyInBook).toStrictEqual([{ key: 'only-book-key', rows: 1, aboveDefault: 1 }])
        expect(report.keysOnlyInExport).toStrictEqual([])
    })

    it('reports each differing field and ignores float noise', () => {
        const report = compareCoverage(book, exported)
        expect(report.differingPairs).toBe(2)
        expect(report.rateDifferences).toStrictEqual([
            { model: 'a/shared', key: 'default', field: 'prompt_token', book: 0.000001, exported: 0.0000011 },
            { model: 'a/shared', key: 'openai', field: 'cache_read_token', book: 1e-7, exported: undefined },
            { model: 'a/shared', key: 'openai', field: 'web_search', book: undefined, exported: 0.01 },
        ])
    })
})

describe('renderCoverageReport()', () => {
    it('renders headline counts, percent changes and both one-sided lists', () => {
        const report = compareCoverage(
            [
                row('a/shared', { default: { prompt_token: 0.000001, completion_token: 0.000002 } }),
                row('a/book-only', { default: { prompt_token: 1, completion_token: 1 } }),
            ],
            [
                row('a/shared', { default: { prompt_token: 0.0000015, completion_token: 0.000001 } }),
                row('a/export-only', { default: { prompt_token: 1, completion_token: 1 } }),
            ]
        )
        const body = renderCoverageReport(report, URL)

        expect(body).toContain(COVERAGE_HEADING)
        expect(body).toContain('- Rows: 2 in llm-costs.json, 2 in the export, 1 in both')
        expect(body).toContain('- (model, key) pairs in both: 1, 1 with a rate difference (2 field(s))')
        expect(body).toContain('| a/shared | `default` | `prompt_token` | 0.000001 | 0.0000015 | +50.0% |')
        expect(body).toContain('| a/shared | `default` | `completion_token` | 0.000002 | 0.000001 | -50.0% |')
        expect(body).toContain(
            '### Only in the export\n\n| Model | Prompt | Completion |\n| --- | --- | --- |\n| a/export-only | 1 | 1 |'
        )
        expect(body).toContain('- Only in llm-costs.json: 1 (0 price from another row at a different rate, 1 unpriced)')
        expect(body).toContain('| a/book-only | unpriced | 1 -> - | 1 -> - | unpriced |')
        expect(body).toMatch(/### Single-source in the export\n\nNone\./)
    })

    it('lists provider keys missing from shared rows with their row counts', () => {
        const report = compareCoverage(
            [
                row('a/b', {
                    default: { prompt_token: 1, completion_token: 1 },
                    'anthropic-fast': { prompt_token: 2, completion_token: 2 },
                }),
            ],
            [
                row('a/b', {
                    default: { prompt_token: 1, completion_token: 1 },
                    'xai-priority': { prompt_token: 2, completion_token: 2 },
                }),
            ]
        )
        const body = renderCoverageReport(report, URL)
        expect(body).toContain(
            '- Provider keys missing from shared rows: 1 only in llm-costs.json, 1 only in the export'
        )
        expect(body).toContain('### Provider keys only in llm-costs.json\n\nEvents on these keys')
        expect(body).toContain('`anthropic-fast` (1 rows, 1 above default)')
        expect(body).toContain('### Provider keys only in the export\n\n`xai-priority` (1 rows, 1 above default)')
    })

    it('bounds the provider key lists', () => {
        const keys = Array.from({ length: 103 }, (_, i) => ({
            key: `k-${String(i).padStart(3, '0')}`,
            rows: 1,
            aboveDefault: 0,
        }))
        const report = { ...compareCoverage([], []), keysOnlyInBook: keys }
        const body = renderCoverageReport(report, URL)
        const list = body.split('Keys priced above `default` on more rows come first.\n\n')[1].split('\n')
        expect(list[0].match(/`k-\d+`/g)).toHaveLength(100)
        expect(list[2]).toBe('...and 3 more.')
    })

    it('lists single-source export rows', () => {
        const report = compareCoverage([], parseCostExport(exportFixture))
        expect(report.singleSourceInExport).toStrictEqual(['deepseek/deepseek-v4'])
        expect(renderCoverageReport(report, URL)).toMatch(
            /- Single-source in the export \(one feed, no second source agreed\): 1\n[\s\S]*### Single-source in the export\n\n`deepseek\/deepseek-v4`/
        )
    })

    it('lists a one-sided rate before any percent change', () => {
        const report = compareCoverage(
            [row('m', { default: { prompt_token: 1, completion_token: 1, image: 1 } })],
            [row('m', { default: { prompt_token: 3, completion_token: 1 } })]
        )
        const body = renderCoverageReport(report, URL)
        expect(body.indexOf('missing in export')).toBeLessThan(body.indexOf('+200.0%'))
    })

    it('bounds the difference table and the model lists', () => {
        const many = Array.from({ length: COVERAGE_DIFF_ROW_LIMIT + 5 }, (_, i) => `m/${String(i).padStart(4, '0')}`)
        const report = compareCoverage(
            many.map((model) => row(model, { default: { prompt_token: 1, completion_token: 1 } })),
            many.map((model) => row(model, { default: { prompt_token: 2, completion_token: 1 } }))
        )
        const newRows = Array.from({ length: COVERAGE_LIST_LIMIT + 3 }, (_, i) => ({
            model: `n/${String(i).padStart(4, '0')}`,
            rates: { prompt: 1, completion: 1 },
        }))
        const body = renderCoverageReport({ ...report, newRows }, URL)
        expect(body).toContain('...and 5 more field difference(s) not listed.')
        expect(body).toContain('...and 3 more.')
        expect(body.split('\n').filter((line) => line.startsWith('| m/'))).toHaveLength(200)
        expect(body.split('\n').filter((line) => line.startsWith('| n/'))).toHaveLength(100)
    })

    it('strips markdown from third-party model ids', () => {
        const report = compareCoverage(
            [],
            [row('a/[x](http://e)|y', { default: { prompt_token: 1, completion_token: 1 } })]
        )
        expect(renderCoverageReport(report, URL)).toContain('| a/xhttp://ey | 1 | 1 |')
    })
})

describe('compareCoverage() dropped rows', () => {
    const rate = (prompt: number, completion: number): Record<string, number> => ({
        prompt_token: prompt,
        completion_token: completion,
    })
    const exported = [
        row('acme/model-x', { default: rate(2, 10) }),
        row('vendor/gemma-9', { default: rate(0.2, 0.4) }),
        row('vendor/model-y', { default: rate(1, 1) }),
    ]

    it('prices each dropped row through the ingestion matcher over the export', () => {
        const report = compareCoverage(
            [
                row('acme/model-x-mini', { default: rate(1, 10) }),
                row('vendor/gemma-9:free', { default: rate(0, 0) }),
                row('vendor/model-y:batch', { default: rate(0.5, 0.5) }),
                row('acme/model-y-same', { default: rate(1, 1) }),
                row('qq/unmatched-qqq', { default: rate(1, 1) }),
                row('acme/claude-2', { default: rate(1, 1) }),
            ],
            exported
        )
        expect(report.droppedRows).toStrictEqual([
            { model: 'qq/unmatched-qqq', book: { prompt: 1, completion: 1 } },
            {
                model: 'vendor/gemma-9:free',
                book: { prompt: 0, completion: 0 },
                landing: { model: 'vendor/gemma-9', source: 'export', rates: { prompt: 0.2, completion: 0.4 } },
            },
            {
                model: 'acme/model-x-mini',
                book: { prompt: 1, completion: 10 },
                landing: { model: 'acme/model-x', source: 'export', rates: { prompt: 2, completion: 10 } },
            },
            {
                model: 'vendor/model-y:batch',
                book: { prompt: 0.5, completion: 0.5 },
                landing: { model: 'vendor/model-y', source: 'export', rates: { prompt: 1, completion: 1 } },
            },
            // Manual rows price first on both sides, so dropping this row changes nothing.
            {
                model: 'acme/claude-2',
                book: { prompt: 0.000008, completion: 0.000024 },
                landing: {
                    model: 'claude-2',
                    source: 'manual',
                    rates: { prompt: 0.000008, completion: 0.000024 },
                },
            },
            {
                model: 'acme/model-y-same',
                book: { prompt: 1, completion: 1 },
                landing: { model: 'vendor/model-y', source: 'export', rates: { prompt: 1, completion: 1 } },
            },
        ])
        expect(report.droppedRows.map(droppedRowChange)).toStrictEqual([
            Number.POSITIVE_INFINITY,
            Number.POSITIVE_INFINITY,
            1,
            1,
            0,
            0,
        ])
    })

    it('prices the before side by bare name through the committed book', () => {
        // The exact match on the unprefixed alias row wins over the authored row.
        const report = compareCoverage(
            [row('acme/model-q', { default: rate(1, 1) }), row('model-q', { default: rate(3, 3) })],
            [row('acme/model-x', { default: rate(2, 10) })]
        )
        expect(report.droppedRows.find((r) => r.model === 'acme/model-q')!.book).toStrictEqual({
            prompt: 3,
            completion: 3,
        })
    })

    it('renders the landing row, both rates and the largest change', () => {
        const body = renderCoverageReport(
            compareCoverage(
                [
                    row('acme/model-x-mini', { default: rate(1, 10) }),
                    row('vendor/gemma-9:free', { default: rate(0, 0) }),
                    row('acme/model-y-same', { default: rate(1, 1) }),
                ],
                exported
            ),
            URL
        )
        expect(body).toContain('- Only in llm-costs.json: 3 (2 price from another row at a different rate, 0 unpriced)')
        expect(body).toContain('| vendor/gemma-9:free | export vendor/gemma-9 | 0 -> 0.2 | 0 -> 0.4 | from 0 |')
        expect(body).toContain('| acme/model-x-mini | export acme/model-x | 1 -> 2 | 10 -> 10 | 100.0% |')
        expect(body).toContain('| acme/model-y-same | export vendor/model-y | 1 -> 1 | 1 -> 1 | same |')
        expect(body.indexOf('gemma-9:free |')).toBeLessThan(body.indexOf('model-x-mini |'))
    })

    it('flags export rows from different authors whose names match after the author', () => {
        const report = compareCoverage(
            [],
            [
                row('anthropic/claude-sonnet-4-5', { default: rate(3, 15) }),
                row('ai21/claude-sonnet-4.5', { default: rate(0, 0) }),
                row('claude-sonnet-4-5', { default: rate(3, 15) }),
                row('acme/model-1', { default: rate(1, 1) }),
                row('acme/model.1', { default: rate(1, 1) }),
            ]
        )
        expect(report.nameCollisions).toStrictEqual([['ai21/claude-sonnet-4.5', 'anthropic/claude-sonnet-4-5']])
        const body = renderCoverageReport(report, URL)
        expect(body).toContain('- Name collisions across authors in the export: 1')
        expect(body).toContain('- `ai21/claude-sonnet-4.5`, `anthropic/claude-sonnet-4-5`')
    })

    it('reports the offline export of 2026-11-12 against the rows it lacks', () => {
        const report = compareCoverage(bookOnlyRows as unknown as ExportedModelRow[], parseCostExport(offlineExport))
        const dropped = report.droppedRows
        const count = (keep: (r: (typeof dropped)[number]) => boolean): number => dropped.filter(keep).length
        expect([report.bookRows, report.exportRows, report.onlyInBook.length]).toStrictEqual([335, 399, 335])
        expect({
            unpriced: count((r) => !r.landing),
            fromZero: count((r) => !!r.landing && droppedRowChange(r) === Number.POSITIVE_INFINITY),
            changed: count((r) => !!r.landing && droppedRowChange(r) > 0),
            same: count((r) => !!r.landing && droppedRowChange(r) === 0),
            freeOrBatch: count((r) => /:(free|batch)$/.test(r.model)),
        }).toStrictEqual({ unpriced: 179, fromZero: 11, changed: 130, same: 26, freeOrBatch: 110 })
        expect(report.nameCollisions).toStrictEqual([])
        const finite = dropped.filter((r) => r.landing && Number.isFinite(droppedRowChange(r)))
        expect(finite.slice(0, 3).map((r) => [r.model, r.landing!.model])).toStrictEqual([
            ['~deepseek/deepseek-flash-latest', 'deepseek/deepseek-flash'],
            ['deepseek/deepseek-v4.1-flash-1017:batch', 'deepseek/deepseek-v4.1-flash-1017'],
            ['cohere/command-a-plus', 'cohere/command-a-plus-05-2026'],
        ])
    })
})
