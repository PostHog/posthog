import fs from 'fs'
import path from 'path'

import { compareModelNames } from '~/ingestion/pipelines/ai/costs/cost-model-matching'
import { PROVIDER_ALIASES } from '~/ingestion/pipelines/ai/costs/provider-matching'
import committedCostsRaw from '~/ingestion/pipelines/ai/costs/providers/llm-costs.json'
import type { ModelCost } from '~/ingestion/pipelines/ai/costs/providers/types'

import {
    type ExportFetcher,
    type ExportedModelRow,
    compareCoverage,
    costExportUrl,
    fetchCostExport,
    renderCoverageReport,
} from './gateway-cost-export'

const PATH_TO_PROVIDERS = path.join(__dirname, '../providers')
const COSTS_FILENAME = 'llm-costs.json'

/** First line of the generated canonical-providers.ts; the merge gate test reads it. */
export const CANONICAL_PROVIDERS_MARKER = '// Auto-generated from the AI gateway cost export - Do not edit manually'

/** Present only when the gateway runs its OpenRouter overlay, which prices the models the catalog lacks. */
export const OVERLAY_KEY = 'openrouter'

const OVERLAY_MISSING = `no row carries the \`${OVERLAY_KEY}\` key: the gateway export lacks its OpenRouter overlay (AI_GATEWAY_CATALOG_OPENROUTER), so ${COSTS_FILENAME} would drop every model only OpenRouter prices`

const carriesOverlay = (rows: ExportedModelRow[]): boolean =>
    rows.some((row) => Object.prototype.hasOwnProperty.call(row.cost, OVERLAY_KEY))

export const generatedSourceProblems = (rows: ExportedModelRow[], canonicalProviders: string): string[] => {
    const problems: string[] = []
    // The export sets provenance on every row; OpenRouter rows never carry it.
    const unsourced = rows.filter((row) => row.provenance === undefined).map((row) => row.model)
    if (unsourced.length > 0) {
        problems.push(
            `${COSTS_FILENAME} is OpenRouter-generated; regenerate from the gateway export before merging (${unsourced.length} row(s) without provenance: ${unsourced.sort().slice(0, 10).join(', ')})`
        )
    }
    if (rows.length > 0 && !carriesOverlay(rows)) {
        problems.push(OVERLAY_MISSING)
    }
    if (!canonicalProviders.startsWith(CANONICAL_PROVIDERS_MARKER)) {
        problems.push(
            'canonical-providers.ts is OpenRouter-generated; regenerate from the gateway export before merging (missing the export marker)'
        )
    }
    return problems
}

/** A run whose export lacks more than this fraction of the committed models writes nothing. */
export const MAX_ROW_DROP_FRACTION = 0.1

/** Name of the env var carrying the summary path, shared with the workflow that sets it. */
export const COST_SUMMARY_ENV = 'COST_SUMMARY_PATH'

/** Set to `true` by a manual workflow run to accept a larger row drop. */
export const ALLOW_ROW_DROP_ENV = 'AI_COSTS_ALLOW_ROW_DROP'

/** Counts committed models the export lacks, so new rows cannot offset lost ones. */
export const checkRetention = (next: ExportedModelRow[], previous: ExportedModelRow[]): void => {
    const exported = new Set(next.map((row) => row.model.toLowerCase()))
    const missing = previous.filter((row) => !exported.has(row.model.toLowerCase())).length
    if (missing > previous.length * MAX_ROW_DROP_FRACTION) {
        throw new Error(
            `data lacks ${missing} of the ${previous.length} models in the committed ${COSTS_FILENAME}, more than ${MAX_ROW_DROP_FRACTION * 100}%`
        )
    }
}

/** Orders rows in ingestion's name order and keys with `default` first, so each run rewrites only what changed. */
export const sortRows = (rows: ExportedModelRow[]): ExportedModelRow[] =>
    [...rows]
        .sort((a, b) => compareModelNames(a.model, b.model))
        .map((row) => {
            const cost: Record<string, ModelCost> = {}
            if (row.cost.default) {
                cost.default = row.cost.default
            }
            for (const key of Object.keys(row.cost)
                .filter((key) => key !== 'default')
                .sort()) {
                cost[key] = row.cost[key]
            }
            return { ...row, cost }
        })

/** Alias targets absent from the export's keys; events with those providers price from `default`. */
export const missingAliasTargets = (rows: ExportedModelRow[]): string[] => {
    const keys = new Set(rows.flatMap((row) => Object.keys(row.cost)))
    return [...new Set(Object.values(PROVIDER_ALIASES))].filter((target) => !keys.has(target)).sort()
}

export const renderMissingAliasTargets = (targets: string[]): string =>
    targets.length === 0
        ? ''
        : [
              '### Provider aliases',
              '',
              `\`PROVIDER_ALIASES\` in provider-matching.ts targets ${targets.length} key(s) the export does not emit. Events with those providers price from \`default\` until the export carries the key:`,
              '',
              targets.map((target) => `\`${target}\``).join(', '),
              '',
          ].join('\n')

export interface GeneratedCosts {
    rows: ExportedModelRow[]
    summary: string
}

export interface GenerateOptions {
    url: string
    previousRows: ExportedModelRow[]
    allowRowDrop?: boolean
    fetchImpl?: ExportFetcher
}

/** Throws before anything is written. */
export const generateCosts = async ({
    url,
    previousRows,
    allowRowDrop = false,
    fetchImpl,
}: GenerateOptions): Promise<GeneratedCosts> => {
    const rows = sortRows(await fetchCostExport(url, fetchImpl))
    if (rows.length === 0) {
        throw new Error(`data has 0 rows; ${COSTS_FILENAME} is never written empty`)
    }
    if (!carriesOverlay(rows)) {
        throw new Error(OVERLAY_MISSING)
    }
    if (allowRowDrop) {
        console.warn(`${ALLOW_ROW_DROP_ENV} is set; skipping the retention check`)
    } else {
        checkRetention(rows, previousRows)
    }
    const sections = [
        renderCoverageReport(compareCoverage(previousRows, rows), url),
        renderMissingAliasTargets(missingAliasTargets(rows)),
    ]
    return { rows, summary: sections.filter((section) => section !== '').join('\n') }
}

const generateCanonicalProviders = (rows: ExportedModelRow[]): void => {
    const keys = new Set<string>()
    for (const row of rows) {
        for (const key of Object.keys(row.cost)) {
            keys.add(key)
        }
    }

    // Alias targets are hand-written against this union; seeding them keeps `provider-matching.ts`
    // typechecking when the export briefly lacks a key.
    for (const target of Object.values(PROVIDER_ALIASES)) {
        keys.add(target)
    }

    const others = [...keys].filter((key) => key !== 'default').sort()
    const providers = keys.has('default') ? ['default', ...others] : others

    const now = new Date()
    const timestamp = `${now.toISOString().split('.')[0].replace('T', ' ')} UTC`
    const typeUnion = providers.map((p) => `    | '${p}'`).join('\n')

    const fileContent = `${CANONICAL_PROVIDERS_MARKER}
// Generated at: ${timestamp}

export type CanonicalProvider =
${typeUnion}
`

    fs.writeFileSync(path.join(PATH_TO_PROVIDERS, 'canonical-providers.ts'), fileContent)
    console.log(`Generated canonical-providers.ts with ${providers.length} provider types`)
}

/** The summary only decorates a PR body, so it goes last and a failed write only warns. */
export const writeOutputs = ({ rows, summary }: GeneratedCosts): void => {
    fs.writeFileSync(path.join(PATH_TO_PROVIDERS, COSTS_FILENAME), JSON.stringify(rows, null, 4))
    console.log(`Wrote ${rows.length} rows to ${COSTS_FILENAME}`)

    generateCanonicalProviders(rows)

    const summaryPath = process.env[COST_SUMMARY_ENV]
    if (!summaryPath) {
        return
    }
    try {
        fs.writeFileSync(summaryPath, summary)
        console.log(`Wrote cost summary to ${summaryPath}`)
    } catch (error) {
        console.warn('Failed to write cost summary:', error)
    }
}

export const main = async (fetchImpl?: ExportFetcher): Promise<void> => {
    const url = costExportUrl()
    console.log(`Fetching costs from ${url}...`)
    const generated = await generateCosts({
        url,
        previousRows: committedCostsRaw as unknown as ExportedModelRow[],
        allowRowDrop: process.env[ALLOW_ROW_DROP_ENV] === 'true',
        fetchImpl,
    })
    // Also logged, so the job log keeps the summary when the PR body is cut or not written.
    console.log(generated.summary)
    writeOutputs(generated)
}

// Only run when invoked directly (`pnpm update-ai-costs`). Importing this
// module from a test must not fetch the export or rewrite the generated files.
if (require.main === module) {
    ;(async () => {
        await main()
    })().catch((e) => {
        console.error('Error updating AI costs:', e)
        process.exit(1)
    })
}
