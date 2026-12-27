import fs from 'fs'
import path from 'path'

import { parseJSON } from '~/common/utils/json-parse'
import { PROVIDER_ALIASES, resolveModelCostForProvider } from '~/ingestion/pipelines/ai/costs/provider-matching'
import type { ModelCostByProvider, ModelCostRow } from '~/ingestion/pipelines/ai/costs/providers/types'

import exportFixture from './fixtures/catalog-costs-export.json'
import { COST_EXPORT_BASE_URL_ENV, COVERAGE_HEADING, type ExportFetcher, parseCostExport } from './gateway-cost-export'
import {
    ALLOW_ROW_DROP_ENV,
    CANONICAL_PROVIDERS_MARKER,
    COST_SUMMARY_ENV,
    MAX_ROW_DROP_FRACTION,
    OVERLAY_KEY,
    checkRetention,
    generateCosts,
    generatedSourceProblems,
    main,
    missingAliasTargets,
    renderMissingAliasTargets,
    sortRows,
    writeOutputs,
} from './update-ai-costs'

const URL = 'https://gateway.example.com/v1/catalog/costs'
const fixtureRows = parseCostExport(exportFixture)

const respond =
    (status: number, body: unknown): ExportFetcher =>
    () =>
        Promise.resolve({ status, json: () => Promise.resolve(body) } as Response)

const rowsNamed = (count: number): typeof fixtureRows =>
    Array.from({ length: count }, (_, i) => ({
        model: `m/${i}`,
        cost: { default: { prompt_token: 1, completion_token: 1 } },
    }))

describe('checkRetention()', () => {
    const previous = rowsNamed(100)

    it('accepts losing exactly the limit', () => {
        expect(() => checkRetention(previous.slice(10), previous)).not.toThrow()
    })

    it('rejects losing more, naming both counts', () => {
        expect(() => checkRetention(previous.slice(11), previous)).toThrow(
            `data lacks 11 of the 100 models in the committed llm-costs.json, more than ${MAX_ROW_DROP_FRACTION * 100}%`
        )
    })

    it('rejects lost models that new rows replace one for one', () => {
        const replaced = [...previous.slice(50), ...rowsNamed(150).slice(100)]
        expect(replaced).toHaveLength(previous.length)
        expect(() => checkRetention(replaced, previous)).toThrow('data lacks 50 of the 100 models')
    })

    it('matches model ids case-insensitively and accepts growth', () => {
        const upper = previous.map((row) => ({ ...row, model: row.model.toUpperCase() }))
        expect(() => checkRetention([...upper, ...rowsNamed(500)], previous)).not.toThrow()
    })
})

describe('sortRows()', () => {
    it('orders rows by model and keys with default first', () => {
        const sorted = sortRows([
            { model: 'b/b', cost: { zeta: fixtureRows[0].cost.default, default: fixtureRows[0].cost.default } },
            {
                model: 'a/a',
                cost: {
                    zeta: fixtureRows[0].cost.default,
                    default: fixtureRows[0].cost.default,
                    alpha: fixtureRows[0].cost.default,
                },
            },
        ])
        expect(sorted.map((row) => row.model)).toStrictEqual(['a/a', 'b/b'])
        expect(Object.keys(sorted[0].cost)).toStrictEqual(['default', 'alpha', 'zeta'])
        expect(Object.keys(sorted[1].cost)).toStrictEqual(['default', 'zeta'])
    })

    it('orders rows by ingestion name order, not code points', () => {
        // Code points put `~` after letters; the en-US collator puts it first.
        const rate = fixtureRows[0].cost.default
        const sorted = sortRows([
            { model: 'b/b', cost: { default: rate } },
            { model: '~a/a', cost: { default: rate } },
        ])
        expect(sorted.map((row) => row.model)).toStrictEqual(['~a/a', 'b/b'])
    })

    it('keeps provenance and single_source for the price book', () => {
        const deepseek = sortRows(fixtureRows).find((row) => row.model === 'deepseek/deepseek-v4')!
        expect(Object.keys(deepseek)).toStrictEqual(['model', 'provenance', 'single_source', 'cost'])
        expect(deepseek).toMatchObject({ provenance: 'feed', single_source: true })
    })
})

describe('missingAliasTargets()', () => {
    it('lists alias targets the export keys do not cover', () => {
        const missing = missingAliasTargets(fixtureRows)
        expect(missing).toContain('xai')
        expect(missing).not.toContain('google-ai-studio')
        expect(missing).not.toContain('amazon-bedrock')
        expect(missing).not.toContain('default')
    })

    it('renders nothing when every target is covered', () => {
        expect(renderMissingAliasTargets([])).toBe('')
        expect(renderMissingAliasTargets(['xai'])).toContain('targets 1 key(s) the export does not emit')
        expect(renderMissingAliasTargets(['xai'])).toContain('price from `default`')
    })
})

describe('generateCosts()', () => {
    it('returns the export rows without served and a coverage summary against the committed rows', async () => {
        const previous = fixtureRows.filter((row) => row.model !== 'z-ai/glm-5.2')
        const generated = await generateCosts({
            url: URL,
            previousRows: previous,
            fetchImpl: respond(200, exportFixture),
        })

        expect(generated.rows).toStrictEqual(sortRows(fixtureRows))
        expect(JSON.stringify(generated.rows)).not.toContain('served')
        expect(generated.summary).toContain(COVERAGE_HEADING)
        expect(generated.summary).toContain(`- Only in the export: 1`)
        expect(generated.summary).toContain('| z-ai/glm-5.2 | 6e-7 | 0.0000022 |')
    })

    it('sorts rows and keys of an export in server order', async () => {
        // Go encodes the cost map with keys in byte order, so `default` is not first on the wire.
        const rate = { prompt_token: 1, completion_token: 1 }
        const generated = await generateCosts({
            url: URL,
            previousRows: [],
            fetchImpl: respond(200, {
                data: [
                    { model: 'b/b', provenance: 'feed', cost: { anthropic: rate, default: rate, openrouter: rate } },
                    { model: 'a/a', provenance: 'feed', cost: { azure: rate, default: rate } },
                ],
            }),
        })
        expect(generated.rows.map((row) => [row.model, Object.keys(row.cost)])).toStrictEqual([
            ['a/a', ['default', 'azure']],
            ['b/b', ['default', 'anthropic', 'openrouter']],
        ])
    })

    it.each([
        ['a 404', respond(404, {}), `GET ${URL} returned 404; expected 200`],
        ['a 503', respond(503, {}), `GET ${URL} returned 503; expected 200`],
        ['a malformed body', respond(200, { data: [{ model: 'a/b' }] }), 'data[0].cost must be an object'],
        ['a transport failure', (() => Promise.reject(new Error('timeout'))) as ExportFetcher, 'failed: timeout'],
    ])('rejects %s', async (_label, fetchImpl, message) => {
        await expect(generateCosts({ url: URL, previousRows: [], fetchImpl })).rejects.toThrow(message)
    })

    it('rejects an export more than 10% smaller than the committed file', async () => {
        await expect(
            generateCosts({ url: URL, previousRows: rowsNamed(100), fetchImpl: respond(200, exportFixture) })
        ).rejects.toThrow('data lacks 100 of the 100 models in the committed llm-costs.json')
    })

    it('rejects an empty export even when allowRowDrop is set', async () => {
        await expect(
            generateCosts({ url: URL, previousRows: [], allowRowDrop: true, fetchImpl: respond(200, { data: [] }) })
        ).rejects.toThrow('data has 0 rows; llm-costs.json is never written empty')
    })

    it('rejects an export without the OpenRouter overlay even when allowRowDrop is set', async () => {
        const withoutOverlay = {
            data: exportFixture.data.map((row) => ({
                ...row,
                cost: Object.fromEntries(Object.entries(row.cost).filter(([key]) => key !== OVERLAY_KEY)),
            })),
        }
        await expect(
            generateCosts({ url: URL, previousRows: [], allowRowDrop: true, fetchImpl: respond(200, withoutOverlay) })
        ).rejects.toThrow('the gateway export lacks its OpenRouter overlay')
    })

    it('accepts a large drop when allowRowDrop is set', async () => {
        jest.spyOn(console, 'warn').mockImplementation(() => {})
        const generated = await generateCosts({
            url: URL,
            previousRows: rowsNamed(100),
            allowRowDrop: true,
            fetchImpl: respond(200, exportFixture),
        })
        expect(generated.rows).toHaveLength(fixtureRows.length)
    })
})

describe('main()', () => {
    afterEach(() => {
        delete process.env[ALLOW_ROW_DROP_ENV]
    })

    it.each([
        ['a 500', respond(500, {}), 'returned 500'],
        [
            'a row drop against the committed file',
            respond(200, exportFixture),
            'models in the committed llm-costs.json',
        ],
    ])('writes nothing on %s', async (_label, fetchImpl, message) => {
        process.env[ALLOW_ROW_DROP_ENV] = 'false'
        const writeSpy = jest.spyOn(fs, 'writeFileSync').mockImplementation(() => {})
        await expect(main(fetchImpl)).rejects.toThrow(message)
        expect(writeSpy).not.toHaveBeenCalled()
    })

    it('enforces the row count when the override is unset', async () => {
        const writeSpy = jest.spyOn(fs, 'writeFileSync').mockImplementation(() => {})
        await expect(main(respond(200, exportFixture))).rejects.toThrow('models in the committed llm-costs.json')
        expect(writeSpy).not.toHaveBeenCalled()
    })

    it('writes nothing on an empty export when the override is true', async () => {
        process.env[ALLOW_ROW_DROP_ENV] = 'true'
        const writeSpy = jest.spyOn(fs, 'writeFileSync').mockImplementation(() => {})
        await expect(main(respond(200, { data: [] }))).rejects.toThrow('data has 0 rows')
        expect(writeSpy).not.toHaveBeenCalled()
    })

    it('writes the export when the override is true', async () => {
        process.env[ALLOW_ROW_DROP_ENV] = 'true'
        jest.spyOn(console, 'warn').mockImplementation(() => {})
        const writeSpy = jest.spyOn(fs, 'writeFileSync').mockImplementation(() => {})
        await main(respond(200, exportFixture))
        const priceBook = writeSpy.mock.calls.find(([file]) => String(file).endsWith('llm-costs.json'))
        expect(parseJSON(String(priceBook![1]))).toEqual(sortRows(fixtureRows))
    })
})

describe('export fixture through ingestion matching', () => {
    const costOf = (model: string): ModelCostByProvider =>
        fixtureRows.find((row) => row.model === model)!.cost as ModelCostByProvider

    it.each([
        ['openai/gpt-5.5', 'openai', 'flex', 'openai-flex'],
        ['openai/gpt-5.5', 'openai', 'priority', 'openai-priority'],
        ['google/gemini-3-pro', 'gemini', 'priority', 'google-ai-studio-priority'],
        ['google/gemini-3-pro', 'google', undefined, 'google-ai-studio'],
        ['google/gemini-3-pro', 'vertex', undefined, 'google-vertex'],
        ['anthropic/claude-sonnet-5', 'bedrock', undefined, 'amazon-bedrock'],
        ['anthropic/claude-sonnet-5', 'aws', undefined, 'amazon-bedrock'],
        ['anthropic/claude-sonnet-5', 'openrouter', undefined, 'default'],
        ['openai/gpt-5.5', 'azure-openai', undefined, 'azure'],
        ['moonshotai/kimi-k3', 'moonshotai', undefined, 'moonshotai'],
        ['deepseek/deepseek-v4', 'deepseek', undefined, 'deepseek'],
        ['deepseek/deepseek-v4', 'fireworks', undefined, 'fireworks-ai'],
        ['deepseek/deepseek-v4', 'Fireworks AI', undefined, 'fireworks-ai'],
        ['deepseek/deepseek-v4', 'together', undefined, 'togetherai'],
        ['deepseek/deepseek-v4', 'deep-seek', undefined, 'deepseek'],
    ])('%s with provider %s and tier %s resolves to %s', (model, provider, tier, expected) => {
        expect(resolveModelCostForProvider(costOf(model), provider, model, tier)?.provider).toBe(expected)
    })
})

describe('writeOutputs()', () => {
    const summaryPath = '/tmp/does-not-matter-cost-summary.md'
    const generated = { rows: sortRows(fixtureRows), summary: `${COVERAGE_HEADING}\n` }

    afterEach(() => {
        delete process.env[COST_SUMMARY_ENV]
    })

    const captureWrites = (): Array<[string, string]> => {
        const writes: Array<[string, string]> = []
        jest.spyOn(fs, 'writeFileSync').mockImplementation(((file: string, body: string) => {
            writes.push([String(file), String(body)])
        }) as never)
        return writes
    }

    it('writes the rows it was handed into the price book', () => {
        const writes = captureWrites()
        writeOutputs(generated)
        const [, body] = writes.find(([f]) => f.endsWith('llm-costs.json'))!
        expect(parseJSON(body)).toEqual(generated.rows)
    })

    it('generates the provider union from the export keys, default first', () => {
        const writes = captureWrites()
        writeOutputs(generated)
        const [, body] = writes.find(([f]) => f.endsWith('canonical-providers.ts'))!
        const union = [...body.matchAll(/\| '([a-z0-9-]+)'/g)].map((match) => match[1])
        expect(union[0]).toBe('default')
        expect(union).toEqual(
            expect.arrayContaining(['openai-flex', 'openai-priority', 'google-ai-studio-priority', 'amazon-bedrock'])
        )
        const keys = [...fixtureRows.flatMap((row) => Object.keys(row.cost)), ...Object.values(PROVIDER_ALIASES)]
        expect(union).toHaveLength(new Set(keys).size)
    })

    it('writes the price book before the summary', () => {
        process.env[COST_SUMMARY_ENV] = summaryPath
        const writes = captureWrites()
        writeOutputs(generated)
        const priceBook = writes.findIndex(([f]) => f.endsWith('llm-costs.json'))
        const summary = writes.findIndex(([f]) => f === summaryPath)
        expect(priceBook).toBeGreaterThanOrEqual(0)
        expect(summary).toBeGreaterThan(priceBook)
        expect(writes[summary][1]).toBe(generated.summary)
    })

    it('keeps alias targets in the union when the export lacks their key', () => {
        const writes = captureWrites()

        writeOutputs({
            rows: [{ model: 'm', cost: { default: { prompt_token: 1e-6, completion_token: 0 } } }],
            summary: '',
        })

        const [, body] = writes.find(([f]) => f.endsWith('canonical-providers.ts'))!
        for (const target of Object.values(PROVIDER_ALIASES)) {
            expect(body).toContain(`| '${target}'`)
        }
    })

    it('does not throw when the summary write fails', () => {
        process.env[COST_SUMMARY_ENV] = summaryPath
        jest.spyOn(console, 'warn').mockImplementation(() => {})
        jest.spyOn(fs, 'writeFileSync').mockImplementation(((file: string) => {
            if (String(file) === summaryPath) {
                throw new Error('scratch disk full')
            }
        }) as never)
        expect(() => writeOutputs(generated)).not.toThrow()
    })

    it('writes no summary when the env var is unset', () => {
        const writes = captureWrites()
        writeOutputs(generated)
        expect(writes.some(([f]) => f === summaryPath)).toBe(false)
    })
})

describe('workflow contract', () => {
    const workflow = fs.readFileSync(
        path.join(__dirname, '../../../../../../../.github/workflows/update-ai-costs.yml'),
        'utf8'
    )

    it('sets the env vars the script reads', () => {
        expect(workflow).toContain(`${COST_SUMMARY_ENV}=`)
        expect(workflow).toContain(`[ -f "$${COST_SUMMARY_ENV}" ]`)
        expect(workflow).toContain(`cat "$${COST_SUMMARY_ENV}" >> "$body_file"`)
        expect(workflow.match(/--body-file "\$body_file"/g) ?? []).toHaveLength(2)
        expect(workflow).toContain(`${COST_EXPORT_BASE_URL_ENV}: https://`)
        expect(workflow).toContain(`${ALLOW_ROW_DROP_ENV}: \${{ inputs.allow_row_drop || false }}`)
        expect(workflow).toMatch(/allow_row_drop:\n\s+description: .+\n\s+type: boolean\n\s+default: false/)
    })

    it('runs once a day on weekdays', () => {
        expect(workflow.match(/- cron:/g) ?? []).toHaveLength(1)
    })
})

describe('module import safety', () => {
    it('does not fetch or write generated files when imported', () => {
        const fetchSpy = jest.spyOn(global, 'fetch' as never).mockImplementation((() => Promise.resolve({})) as never)
        const writeSpy = jest.spyOn(fs, 'writeFileSync').mockImplementation(() => {})

        jest.isolateModules(() => {
            require('./update-ai-costs')
        })

        expect(fetchSpy).not.toHaveBeenCalled()
        expect(writeSpy).not.toHaveBeenCalled()
    })
})

describe('merge precondition', () => {
    const providersDir = path.join(__dirname, '../providers')
    const readCommitted = (): [typeof fixtureRows, string] => [
        parseJSON(fs.readFileSync(path.join(providersDir, 'llm-costs.json'), 'utf8')),
        fs.readFileSync(path.join(providersDir, 'canonical-providers.ts'), 'utf8'),
    ]

    // Fails until the committed files are regenerated from the live gateway export.
    it('the committed llm-costs.json and canonical-providers.ts are generated from the gateway export', () => {
        expect(generatedSourceProblems(...readCommitted())).toStrictEqual([])
    })

    it('passes on files generated from the export fixture', () => {
        const writes: Array<[string, string]> = []
        jest.spyOn(fs, 'writeFileSync').mockImplementation(((file: string, body: string) => {
            writes.push([String(file), String(body)])
        }) as never)
        writeOutputs({ rows: sortRows(fixtureRows), summary: '' })
        const body = (suffix: string): string => writes.find(([f]) => f.endsWith(suffix))![1]
        expect(
            generatedSourceProblems(parseJSON(body('llm-costs.json')), body('canonical-providers.ts'))
        ).toStrictEqual([])
    })

    it('passes on export rows with keys outside the contract tier mapping', () => {
        const rows = [
            {
                model: 'a/b',
                provenance: 'curated' as const,
                cost: {
                    default: fixtureRows[0].cost.default,
                    'new-host-priority': fixtureRows[0].cost.default,
                    [OVERLAY_KEY]: fixtureRows[0].cost.default,
                },
            },
        ]
        expect(generatedSourceProblems(rows, `${CANONICAL_PROVIDERS_MARKER}\n`)).toStrictEqual([])
    })

    it('names an export without the OpenRouter overlay', () => {
        const rows = [{ model: 'a/b', provenance: 'feed' as const, cost: { default: fixtureRows[0].cost.default } }]
        expect(generatedSourceProblems(rows, `${CANONICAL_PROVIDERS_MARKER}\n`)).toStrictEqual([
            expect.stringContaining('the gateway export lacks its OpenRouter overlay'),
        ])
    })

    it('names each file that is not from the export', () => {
        const rows: ModelCostRow[] = [
            { model: 'c/d', cost: { default: fixtureRows[0].cost.default } },
            {
                model: 'a/b',
                provenance: 'feed' as const,
                cost: { default: fixtureRows[0].cost.default, [OVERLAY_KEY]: fixtureRows[0].cost.default },
            },
            { model: 'a/c', cost: { default: fixtureRows[0].cost.default } },
        ]
        const problems = generatedSourceProblems(rows, '// Auto-generated from OpenRouter API - Do not edit manually\n')
        expect(problems).toHaveLength(2)
        expect(problems[0]).toContain(
            'llm-costs.json is OpenRouter-generated; regenerate from the gateway export before merging'
        )
        expect(problems[0]).toContain('(2 row(s) without provenance: a/c, c/d)')
        expect(problems[1]).toContain('canonical-providers.ts is OpenRouter-generated')
    })
})
