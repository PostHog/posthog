import { CostModelSource, findCostFromModel } from '~/ingestion/pipelines/ai/costs/cost-model-matching'
import { normalizeProviderKey } from '~/ingestion/pipelines/ai/costs/provider-matching'
import type { CostProvenance, ModelCost, ModelCostRow } from '~/ingestion/pipelines/ai/costs/providers/types'

/** The update-ai-costs workflow sets this env var, so rename both together. */
export const COST_EXPORT_BASE_URL_ENV = 'AI_GATEWAY_COST_EXPORT_BASE_URL'
export const DEFAULT_COST_EXPORT_BASE_URL = 'https://ai-gateway.us.posthog.com'
export const COST_EXPORT_PATH = '/v1/catalog/costs'
const EXPORT_REQUEST_TIMEOUT_MS = 30_000

/** Rows rendered per coverage list before the remainder collapses into a count line. */
export const COVERAGE_LIST_LIMIT = 100
export const COVERAGE_DIFF_ROW_LIMIT = 200

/** Below this relative gap two rates count as equal, so float noise is not a difference. */
const RATE_EQUALITY_TOLERANCE = 1e-9

/** Keys are interpolated into canonical-providers.ts as string literals. */
const PROVIDER_KEY_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
/** A field outside ModelCost would be written and never priced, so it fails the parse. */
const COST_FIELDS: Record<keyof ModelCost, true> = {
    prompt_token: true,
    completion_token: true,
    cache_read_token: true,
    cache_write_token: true,
    cache_write_1h_token: true,
    request: true,
    web_search: true,
    image: true,
    image_output: true,
    audio: true,
    audio_output: true,
    input_audio_cache: true,
    input_image_cache: true,
    internal_reasoning: true,
    long_context_threshold: true,
    long_context_prompt_token: true,
    long_context_completion_token: true,
    long_context_cache_read_token: true,
    long_context_cache_write_token: true,
}
const REQUIRED_COST_FIELDS = ['prompt_token', 'completion_token'] as const
const LONG_CONTEXT_RATE_FIELDS = [
    'long_context_prompt_token',
    'long_context_completion_token',
    'long_context_cache_read_token',
    'long_context_cache_write_token',
] as const
/** The gateway rejects a long-context tariff without both billed rates, so the export never carries one. */
const REQUIRED_LONG_CONTEXT_FIELDS = ['long_context_prompt_token', 'long_context_completion_token'] as const
const INTEGER_COST_FIELDS = new Set(['long_context_threshold'])
const PROVENANCES: readonly CostProvenance[] = ['feed', 'curated', 'manual']

export interface ExportedModelRow {
    model: string
    provenance?: CostProvenance
    single_source?: true
    cost: Record<string, ModelCost>
}

export type ExportFetcher = (url: string, init: { signal: AbortSignal; redirect: 'error' }) => Promise<Response>

export const costExportUrl = (): string => {
    const base = process.env[COST_EXPORT_BASE_URL_ENV] || DEFAULT_COST_EXPORT_BASE_URL
    return `${base.replace(/\/+$/, '')}${COST_EXPORT_PATH}`
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

const describeValue = (value: unknown): string => {
    const text = value === undefined ? 'undefined' : JSON.stringify(value)
    return text.length > 60 ? `${text.slice(0, 60)}...` : text
}

const parseTierCost = (raw: unknown, at: string): ModelCost => {
    if (!isRecord(raw)) {
        throw new Error(`${at} must be an object, got ${describeValue(raw)}`)
    }
    for (const field of REQUIRED_COST_FIELDS) {
        if (raw[field] === undefined) {
            throw new Error(`${at}.${field} is required`)
        }
    }
    for (const [field, value] of Object.entries(raw)) {
        if (!Object.hasOwn(COST_FIELDS, field)) {
            throw new Error(`${at} field must be a ModelCost field, got ${describeValue(field)}`)
        }
        if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
            throw new Error(`${at}.${field} must be a non-negative number, got ${describeValue(value)}`)
        }
        if (INTEGER_COST_FIELDS.has(field) && !Number.isInteger(value)) {
            throw new Error(`${at}.${field} must be an integer, got ${describeValue(value)}`)
        }
    }
    const threshold = raw.long_context_threshold
    if (threshold === undefined) {
        const orphan = LONG_CONTEXT_RATE_FIELDS.find((field) => raw[field] !== undefined)
        if (orphan) {
            throw new Error(`${at}.${orphan} requires long_context_threshold`)
        }
    } else {
        if (threshold === 0) {
            throw new Error(`${at}.long_context_threshold must be positive, got 0`)
        }
        for (const field of REQUIRED_LONG_CONTEXT_FIELDS) {
            if (!raw[field]) {
                throw new Error(
                    `${at}.${field} must be positive when long_context_threshold is set, got ${describeValue(raw[field])}`
                )
            }
        }
    }
    return raw as unknown as ModelCost
}

/** Validates the export body and returns its rows without `served`. Throws on the first bad field. */
export const parseCostExport = (body: unknown): ExportedModelRow[] => {
    if (!isRecord(body)) {
        throw new Error(`body must be a JSON object, got ${describeValue(body)}`)
    }
    if (!Array.isArray(body.data)) {
        throw new Error(`data must be an array, got ${describeValue(body.data)}`)
    }

    const seen = new Set<string>()
    return body.data.map((raw: unknown, index: number): ExportedModelRow => {
        const at = `data[${index}]`
        if (!isRecord(raw)) {
            throw new Error(`${at} must be an object, got ${describeValue(raw)}`)
        }
        const { model, cost, provenance, single_source } = raw
        if (typeof model !== 'string' || model === '') {
            throw new Error(`${at}.model must be a non-empty string, got ${describeValue(model)}`)
        }
        const modelKey = model.toLowerCase()
        if (modelKey in Object.prototype) {
            throw new Error(`${at}.model must not name an Object.prototype member, got ${describeValue(model)}`)
        }
        if (seen.has(modelKey)) {
            throw new Error(`${at}.model ${describeValue(model)} appears more than once`)
        }
        seen.add(modelKey)
        if (!isRecord(cost)) {
            throw new Error(`${at}.cost must be an object, got ${describeValue(cost)}`)
        }
        if (cost.default === undefined) {
            throw new Error(`${at}.cost.default is required`)
        }
        if (provenance !== undefined && !PROVENANCES.includes(provenance as CostProvenance)) {
            throw new Error(
                `${at}.provenance must be one of ${PROVENANCES.join(', ')}, got ${describeValue(provenance)}`
            )
        }
        if (single_source !== undefined && typeof single_source !== 'boolean') {
            throw new Error(`${at}.single_source must be a boolean, got ${describeValue(single_source)}`)
        }

        const parsed: Record<string, ModelCost> = {}
        for (const [key, tier] of Object.entries(cost)) {
            if (!PROVIDER_KEY_PATTERN.test(key)) {
                throw new Error(`${at}.cost key must match ${PROVIDER_KEY_PATTERN}, got ${describeValue(key)}`)
            }
            parsed[key] = parseTierCost(tier, `${at}.cost.${key}`)
        }
        return {
            model,
            ...(provenance !== undefined && { provenance: provenance as CostProvenance }),
            ...(single_source === true && { single_source: true as const }),
            cost: parsed,
        }
    })
}

export const fetchCostExport = async (
    url: string,
    // eslint-disable-next-line no-restricted-globals
    fetchImpl: ExportFetcher = (target, init) => fetch(target, init)
): Promise<ExportedModelRow[]> => {
    let res: Response
    try {
        // A redirect would commit another origin's prices under the configured URL.
        res = await fetchImpl(url, { signal: AbortSignal.timeout(EXPORT_REQUEST_TIMEOUT_MS), redirect: 'error' })
    } catch (error) {
        throw new Error(`GET ${url} failed: ${error instanceof Error ? error.message : String(error)}`)
    }
    if (res.status !== 200) {
        throw new Error(`GET ${url} returned ${res.status}; expected 200`)
    }

    let body: unknown
    try {
        body = await res.json()
    } catch {
        // The parser's message quotes the body, which reaches the Actions log.
        throw new Error(`GET ${url} body is not JSON`)
    }
    try {
        return parseCostExport(body)
    } catch (error) {
        throw new Error(`GET ${url} body is malformed: ${error instanceof Error ? error.message : String(error)}`)
    }
}

export interface RateDifference {
    model: string
    key: string
    field: string
    book: number | undefined
    exported: number | undefined
}

export interface KeyCount {
    key: string
    rows: number
    /** Rows where this key's prompt or completion rate is above the row's `default`, so losing it lowers the price. */
    aboveDefault: number
}

export interface RowRates {
    prompt: number
    completion: number
}

export interface NewRow {
    model: string
    rates: RowRates
}

export interface DroppedRow {
    model: string
    /** The committed book's rates for this model, as ingestion matches it. */
    book: RowRates
    /** The row ingestion prices this model from once only the export is left; undefined when none matches. */
    landing?: { model: string; source: 'manual' | 'export'; rates: RowRates }
}

export interface CoverageReport {
    bookRows: number
    exportRows: number
    sharedRows: number
    onlyInBook: string[]
    onlyInExport: string[]
    /** One entry per `onlyInBook` row, largest price change first. */
    droppedRows: DroppedRow[]
    newRows: NewRow[]
    /** Export rows from different authors whose names match after the author, so a bare-name event can price from either. */
    nameCollisions: string[][]
    singleSourceInExport: string[]
    /** Provider keys carried on only one side of a shared row, with the number of rows each misses. */
    keysOnlyInBook: KeyCount[]
    keysOnlyInExport: KeyCount[]
    sharedPairs: number
    differingPairs: number
    rateDifferences: RateDifference[]
}

const ratesEqual = (a: number | undefined, b: number | undefined): boolean => {
    if (a === undefined || b === undefined) {
        return a === b
    }
    return Math.abs(a - b) <= RATE_EQUALITY_TOLERANCE * Math.max(Math.abs(a), Math.abs(b))
}

export const percentChange = (difference: RateDifference): number | undefined =>
    difference.book === undefined || difference.exported === undefined || difference.book === 0
        ? undefined
        : ((difference.exported - difference.book) / difference.book) * 100

const countKey = (counts: Map<string, KeyCount>, key: string, row: ExportedModelRow): void => {
    const entry = counts.get(key) ?? { key, rows: 0, aboveDefault: 0 }
    const rates = row.cost[key]
    const base = row.cost.default
    entry.rows += 1
    if (base && (rates.prompt_token > base.prompt_token || rates.completion_token > base.completion_token)) {
        entry.aboveDefault += 1
    }
    counts.set(key, entry)
}

const sortKeyCounts = (counts: Map<string, KeyCount>): KeyCount[] =>
    [...counts.values()].sort(
        (a, b) => b.aboveDefault - a.aboveDefault || b.rows - a.rows || a.key.localeCompare(b.key)
    )

const defaultRates = (row: { cost: Record<string, ModelCost | undefined> }): RowRates => ({
    prompt: row.cost.default?.prompt_token ?? 0,
    completion: row.cost.default?.completion_token ?? 0,
})

const relativeChange = (from: number, to: number): number =>
    from === to ? 0 : from === 0 ? Number.POSITIVE_INFINITY : Math.abs(to - from) / from

/** Largest relative change across prompt and completion; infinite when the model ends up unpriced. */
export const droppedRowChange = (row: DroppedRow): number =>
    row.landing === undefined
        ? Number.POSITIVE_INFINITY
        : Math.max(
              relativeChange(row.book.prompt, row.landing.rates.prompt),
              relativeChange(row.book.completion, row.landing.rates.completion)
          )

const bareName = (model: string): string => model.toLowerCase().split('/').pop() ?? model.toLowerCase()

const matchRates = (
    model: string,
    table: Record<string, ModelCostRow>
): { model: string; source: 'manual' | 'export'; rates: RowRates } | undefined => {
    const match = findCostFromModel(model, {}, table)
    return match
        ? {
              model: match.cost.model,
              source: match.source === CostModelSource.Manual ? 'manual' : 'export',
              rates: { prompt: match.cost.cost.prompt_token, completion: match.cost.cost.completion_token },
          }
        : undefined
}

// Prices a bare-name event against the committed book and against the export that replaces it.
const resolveDropped = (
    bookRow: ExportedModelRow,
    bookTable: Record<string, ModelCostRow>,
    exportTable: Record<string, ModelCostRow>
): DroppedRow => {
    const name = bareName(bookRow.model)
    const landing = matchRates(name, exportTable)
    return {
        model: bookRow.model.toLowerCase(),
        book: matchRates(name, bookTable)?.rates ?? defaultRates(bookRow),
        ...(landing && { landing }),
    }
}

// Unprefixed rows are aliases of an authored row, so only authored rows can collide.
const findNameCollisions = (rows: ExportedModelRow[]): string[][] => {
    const byName = new Map<string, string[]>()
    for (const row of rows.filter((row) => row.model.includes('/'))) {
        const name = normalizeProviderKey(bareName(row.model))
        byName.set(name, [...(byName.get(name) ?? []), row.model.toLowerCase()])
    }
    return [...byName.values()]
        .filter((models) => new Set(models.map((model) => model.split('/')[0])).size > 1)
        .map((models) => [...models].sort())
        .sort((a, b) => a[0].localeCompare(b[0]))
}

/** Rows match on lowercased model id; within a shared row, pairs match on provider key. */
export const compareCoverage = (book: ExportedModelRow[], exported: ExportedModelRow[]): CoverageReport => {
    const bookByModel = new Map(book.map((row) => [row.model.toLowerCase(), row]))
    const exportByModel = new Map(exported.map((row) => [row.model.toLowerCase(), row]))

    const onlyInBook = [...bookByModel.keys()].filter((model) => !exportByModel.has(model)).sort()
    const onlyInExport = [...exportByModel.keys()].filter((model) => !bookByModel.has(model)).sort()
    const singleSourceInExport = [...exportByModel.entries()]
        .filter(([, row]) => row.single_source === true)
        .map(([model]) => model)
        .sort()

    const bookOnlyKeys = new Map<string, KeyCount>()
    const exportOnlyKeys = new Map<string, KeyCount>()
    let sharedRows = 0
    let sharedPairs = 0
    let differingPairs = 0
    const rateDifferences: RateDifference[] = []
    for (const [model, bookRow] of [...bookByModel.entries()].sort(([a], [b]) => a.localeCompare(b))) {
        const exportRow = exportByModel.get(model)
        if (!exportRow) {
            continue
        }
        sharedRows += 1
        for (const key of Object.keys(exportRow.cost)) {
            if (!bookRow.cost[key]) {
                countKey(exportOnlyKeys, key, exportRow)
            }
        }
        for (const key of Object.keys(bookRow.cost).sort()) {
            const bookCost = bookRow.cost[key] as unknown as Record<string, number | undefined> | undefined
            const exportCost = exportRow.cost[key] as unknown as Record<string, number | undefined> | undefined
            if (bookCost && !exportCost) {
                countKey(bookOnlyKeys, key, bookRow)
            }
            if (!bookCost || !exportCost) {
                continue
            }
            sharedPairs += 1
            const fields = [...new Set([...Object.keys(bookCost), ...Object.keys(exportCost)])].sort()
            const differences = fields
                .filter((field) => !ratesEqual(bookCost[field], exportCost[field]))
                .map((field) => ({ model, key, field, book: bookCost[field], exported: exportCost[field] }))
            if (differences.length > 0) {
                differingPairs += 1
                rateDifferences.push(...differences)
            }
        }
    }

    const bookTable = Object.fromEntries(bookByModel) as unknown as Record<string, ModelCostRow>
    const exportTable = Object.fromEntries(exportByModel) as unknown as Record<string, ModelCostRow>
    const droppedRows = onlyInBook
        .map((model) => resolveDropped(bookByModel.get(model)!, bookTable, exportTable))
        .sort((a, b) => droppedRowChange(b) - droppedRowChange(a) || a.model.localeCompare(b.model))

    return {
        bookRows: bookByModel.size,
        exportRows: exportByModel.size,
        sharedRows,
        onlyInBook,
        onlyInExport,
        droppedRows,
        newRows: onlyInExport.map((model) => ({ model, rates: defaultRates(exportByModel.get(model)!) })),
        nameCollisions: findNameCollisions(exported),
        singleSourceInExport,
        keysOnlyInBook: sortKeyCounts(bookOnlyKeys),
        keysOnlyInExport: sortKeyCounts(exportOnlyKeys),
        sharedPairs,
        differingPairs,
        rateDifferences,
    }
}

/** Confines a third-party string to inert text in one table cell or code span. An allowlist,
 * because a denylist has to anticipate every markdown construct that renders. */
export const sanitizeCell = (value: string): string =>
    value
        .replace(/[\r\n]+/g, ' ')
        .replace(/[^A-Za-z0-9._:/ -]+/g, '')
        .trim()
        .slice(0, 120)

const renderRate = (value: number | undefined): string => (value === undefined ? '-' : String(value))

const renderChange = (difference: RateDifference): string => {
    if (difference.exported === undefined) {
        return 'missing in export'
    }
    if (difference.book === undefined) {
        return 'new in export'
    }
    const percent = percentChange(difference)
    if (percent === undefined) {
        return 'from 0'
    }
    return `${percent > 0 ? '+' : ''}${percent.toFixed(1)}%`
}

/** Absolute percent, with a rate present on one side only sorting first. */
const changeMagnitude = (difference: RateDifference): number => {
    const percent = percentChange(difference)
    return percent === undefined ? Number.POSITIVE_INFINITY : Math.abs(percent)
}

const renderModelList = (models: string[]): string[] => {
    if (models.length === 0) {
        return ['None.']
    }
    const shown = models.slice(0, COVERAGE_LIST_LIMIT).map((model) => `\`${sanitizeCell(model)}\``)
    const lines = [shown.join(', ')]
    if (models.length > COVERAGE_LIST_LIMIT) {
        lines.push('', `...and ${models.length - COVERAGE_LIST_LIMIT} more.`)
    }
    return lines
}

const renderBounded = (total: number, lines: string[]): string[] =>
    total > COVERAGE_LIST_LIMIT ? [...lines, '', `...and ${total - COVERAGE_LIST_LIMIT} more.`] : lines

const renderNewRows = (rows: NewRow[]): string[] =>
    rows.length === 0
        ? ['None.']
        : renderBounded(rows.length, [
              '| Model | Prompt | Completion |',
              '| --- | --- | --- |',
              ...rows
                  .slice(0, COVERAGE_LIST_LIMIT)
                  .map(({ model, rates }) => `| ${sanitizeCell(model)} | ${rates.prompt} | ${rates.completion} |`),
          ])

const renderDroppedChange = (row: DroppedRow): string => {
    if (row.landing === undefined) {
        return 'unpriced'
    }
    const change = droppedRowChange(row)
    return change === Number.POSITIVE_INFINITY ? 'from 0' : change === 0 ? 'same' : `${(change * 100).toFixed(1)}%`
}

const renderDroppedRows = (rows: DroppedRow[]): string[] =>
    rows.length === 0
        ? ['None.']
        : renderBounded(rows.length, [
              'Each row shows what an event naming the model without its author prices at today and once this row is gone (`$ai_provider` unset, `default` rates per token), largest change first.',
              '',
              '| Model | Prices from | Prompt | Completion | Largest change |',
              '| --- | --- | --- | --- | --- |',
              ...rows.slice(0, COVERAGE_LIST_LIMIT).map((row) => {
                  const landing = row.landing
                  const from = landing ? `${landing.source} ${sanitizeCell(landing.model)}` : 'unpriced'
                  const prompt = `${row.book.prompt} -> ${landing ? landing.rates.prompt : '-'}`
                  const completion = `${row.book.completion} -> ${landing ? landing.rates.completion : '-'}`
                  return `| ${sanitizeCell(row.model)} | ${from} | ${prompt} | ${completion} | ${renderDroppedChange(row)} |`
              }),
          ])

const renderNameCollisions = (groups: string[][]): string[] =>
    groups.length === 0
        ? ['None.']
        : renderBounded(groups.length, [
              'An event that names one of these models without its author prices from the row carrying its `$ai_provider` key, then the shortest name, then name order.',
              '',
              ...groups
                  .slice(0, COVERAGE_LIST_LIMIT)
                  .map((models) => `- ${models.map((model) => `\`${sanitizeCell(model)}\``).join(', ')}`),
          ])

const renderKeyCounts = (counts: KeyCount[]): string[] => {
    if (counts.length === 0) {
        return ['None.']
    }
    const shown = counts
        .slice(0, COVERAGE_LIST_LIMIT)
        .map(({ key, rows, aboveDefault }) => `\`${sanitizeCell(key)}\` (${rows} rows, ${aboveDefault} above default)`)
    const lines = [shown.join(', ')]
    if (counts.length > COVERAGE_LIST_LIMIT) {
        lines.push('', `...and ${counts.length - COVERAGE_LIST_LIMIT} more.`)
    }
    return lines
}

export const COVERAGE_HEADING = '## Gateway catalog coverage'

export const renderCoverageReport = (report: CoverageReport, url: string): string => {
    const lines = [
        COVERAGE_HEADING,
        '',
        `Compares the committed \`llm-costs.json\` with \`GET ${sanitizeCell(url)}\`, which this run writes in its place.`,
        '',
        `- Rows: ${report.bookRows} in llm-costs.json, ${report.exportRows} in the export, ${report.sharedRows} in both`,
        `- Only in llm-costs.json: ${report.onlyInBook.length} (${report.droppedRows.filter((row) => row.landing && droppedRowChange(row) > 0).length} price from another row at a different rate, ${report.droppedRows.filter((row) => !row.landing).length} unpriced)`,
        `- Only in the export: ${report.onlyInExport.length}`,
        `- Single-source in the export (one feed, no second source agreed): ${report.singleSourceInExport.length}`,
        `- Name collisions across authors in the export: ${report.nameCollisions.length}`,
        `- Provider keys missing from shared rows: ${report.keysOnlyInBook.length} only in llm-costs.json, ${report.keysOnlyInExport.length} only in the export`,
        `- (model, key) pairs in both: ${report.sharedPairs}, ${report.differingPairs} with a rate difference (${report.rateDifferences.length} field(s))`,
        '',
        '### Rate differences',
        '',
    ]

    if (report.rateDifferences.length === 0) {
        lines.push('None.')
    } else {
        lines.push(
            '| Model | Key | Field | llm-costs.json | Export | Change |',
            '| --- | --- | --- | --- | --- | --- |'
        )
        const ordered = [...report.rateDifferences].sort(
            (a, b) =>
                changeMagnitude(b) - changeMagnitude(a) ||
                a.model.localeCompare(b.model) ||
                a.key.localeCompare(b.key) ||
                a.field.localeCompare(b.field)
        )
        for (const difference of ordered.slice(0, COVERAGE_DIFF_ROW_LIMIT)) {
            lines.push(
                `| ${sanitizeCell(difference.model)} | \`${sanitizeCell(difference.key)}\` | \`${difference.field}\` | ${renderRate(difference.book)} | ${renderRate(difference.exported)} | ${renderChange(difference)} |`
            )
        }
        if (ordered.length > COVERAGE_DIFF_ROW_LIMIT) {
            lines.push('', `...and ${ordered.length - COVERAGE_DIFF_ROW_LIMIT} more field difference(s) not listed.`)
        }
    }

    lines.push(
        '',
        '### Only in the export',
        '',
        ...renderNewRows(report.newRows),
        '',
        '### Only in llm-costs.json',
        '',
        ...renderDroppedRows(report.droppedRows),
        '',
        '### Name collisions across authors in the export',
        '',
        ...renderNameCollisions(report.nameCollisions),
        '',
        '### Single-source in the export',
        '',
        ...renderModelList(report.singleSourceInExport),
        '',
        '### Provider keys only in llm-costs.json',
        '',
        'Events on these keys price from another key of the same row once the export is the price book. Keys priced above `default` on more rows come first.',
        '',
        ...renderKeyCounts(report.keysOnlyInBook),
        '',
        '### Provider keys only in the export',
        '',
        ...renderKeyCounts(report.keysOnlyInExport),
        ''
    )
    return lines.join('\n')
}
