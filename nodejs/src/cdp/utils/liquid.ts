import { Context, Emitter, Liquid, Tag, TagToken, Template, TopLevelToken } from 'liquidjs'

import { rowScopedTriggerTypeForEvent } from '../schema/hogflow'
import { HogFunctionInvocationGlobalsWithInputs } from '../types'
import { deadlineRemainingMs, throwIfDeadlinePassed } from './deadline'

const LIQUID_PARSE_LIMIT_CHARS = 5_000_000
const LIQUID_MEMORY_LIMIT_UNITS = 1_000_000
export const LIQUID_RENDER_LIMIT_MS = 500
const LIQUID_OUTPUT_LIMIT_CHARS = 10_000_000

const LIQUID_TAG_CLOSERS: Record<string, string> = { '{': '}}', '%': '%}' }

const LIQUID_UNBOUNDED_FILTERS = ['where_exp', 'find_exp', 'find_index_exp', 'reject_exp', 'group_by_exp']

export const EMAIL_BODY_TAG_LIMIT = 10_000

const LIQUID_BLOCK_OPENER = /-?[\s\u180E]*liquid/y

const countStatementLines = (body: string): number => {
    let count = 0
    for (const line of body.split('\n')) {
        if (line.trim() !== '') {
            count++
        }
    }
    return count
}

export const countLiquidTags = (template: string): number => {
    const parsed = decodeLiquidTags(template)
    let count = 0
    let statementsCountedUntil = 0
    for (let at = parsed.indexOf('{'); at !== -1; at = parsed.indexOf('{', at + 1)) {
        const next = parsed[at + 1]
        if (next !== '{' && next !== '%') {
            continue
        }
        count++
        at++
        LIQUID_BLOCK_OPENER.lastIndex = at + 1
        if (next === '%' && at >= statementsCountedUntil && LIQUID_BLOCK_OPENER.test(parsed)) {
            const end = parsed.indexOf('%}', LIQUID_BLOCK_OPENER.lastIndex)
            statementsCountedUntil = end === -1 ? parsed.length : end
            count += countStatementLines(parsed.slice(LIQUID_BLOCK_OPENER.lastIndex, statementsCountedUntil))
        }
    }
    return count
}

export class LiquidRenderBudget {
    private usedMs = 0
    private outputChars = 0

    constructor(private readonly deadline?: AbortSignal) {}

    remainingMs(): number {
        const ownMs = Math.max(0, LIQUID_RENDER_LIMIT_MS - this.usedMs)
        const deadlineMs = deadlineRemainingMs(this.deadline)
        return deadlineMs === undefined ? ownMs : Math.min(ownMs, Math.ceil(deadlineMs) + 1)
    }

    throwIfDeadlinePassed(): void {
        throwIfDeadlinePassed(this.deadline)
    }

    useTime(ms: number): void {
        this.usedMs += ms
    }

    useOutput(chars: number): void {
        this.outputChars += chars
        if (this.outputChars > LIQUID_OUTPUT_LIMIT_CHARS) {
            throw new Error(`liquid output limit exceeded (${LIQUID_OUTPUT_LIMIT_CHARS} characters per invocation)`)
        }
    }
}

const decodeEntities = (tag: string): string => {
    return tag
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&quot;/g, '"')
        .replace(/&#x27;/g, "'")
        .replace(/&amp;/g, '&')
}

const decodeEncodedSpaces = (tag: string): string => {
    if (!tag.includes('%20')) {
        return tag
    }
    let out = ''
    let quote = ''
    let escaped = false
    for (let i = 0; i < tag.length; i++) {
        const char = tag[i]
        if (quote) {
            if (escaped) {
                escaped = false
            } else if (char === '\\') {
                escaped = true
            } else if (char === quote) {
                quote = ''
            }
        } else if (char === '"' || char === "'") {
            quote = char
        } else if (tag.startsWith('%20', i)) {
            out += ' '
            i += 2
            continue
        }
        out += char
    }
    return out
}

const decodeLiquidTags = (template: string): string => {
    let out = ''
    let cursor = 0
    const exhausted = new Set<string>()

    while (cursor < template.length) {
        const open = template.indexOf('{', cursor)
        if (open === -1) {
            break
        }
        const closer = LIQUID_TAG_CLOSERS[template[open + 1]]
        const close = closer && !exhausted.has(closer) ? template.indexOf(closer, open + 2) : -1
        if (close === -1) {
            if (closer) {
                exhausted.add(closer)
            }
            out += template.slice(cursor, open + 1)
            cursor = open + 1
            continue
        }
        out += template.slice(cursor, open) + decodeEncodedSpaces(decodeEntities(template.slice(open, close + 2)))
        cursor = close + 2
    }

    return out + template.slice(cursor)
}

const REGION_CURRENCIES: Record<string, string> = {
    US: 'USD',
    GB: 'GBP',
    CA: 'CAD',
    AU: 'AUD',
    NZ: 'NZD',
    IN: 'INR',
    JP: 'JPY',
    CH: 'CHF',
    SE: 'SEK',
    NO: 'NOK',
    DK: 'DKK',
    PL: 'PLN',
    BR: 'BRL',
    MX: 'MXN',
    ...Object.fromEntries(
        ['AT', 'BE', 'DE', 'ES', 'FI', 'FR', 'GR', 'IE', 'IT', 'LU', 'NL', 'PT'].map((region) => [region, 'EUR'])
    ),
}

const LANGUAGE_REGIONS: Record<string, string> = {
    en: 'US',
    fr: 'FR',
    de: 'DE',
    es: 'ES',
    it: 'IT',
    nl: 'NL',
    pt: 'PT',
    fi: 'FI',
    sv: 'SE',
    da: 'DK',
    nb: 'NO',
    no: 'NO',
    pl: 'PL',
    ja: 'JP',
}
const LOCALE_ARGUMENT = /^([a-z]{2})(?:[-_]([a-z]{2}))?$/i
const CURRENCY_CODE = /^[a-z]{3}$/i

const resolveCurrencyFormat = (first: unknown, second: unknown): [string, string] | null => {
    if (first === undefined) {
        return ['en-US', 'USD']
    }
    if (typeof first !== 'string' || (second !== undefined && typeof second !== 'string')) {
        return null
    }
    if (second === undefined && CURRENCY_CODE.test(first)) {
        return ['en-US', first.toUpperCase()]
    }
    const locale = LOCALE_ARGUMENT.exec(first)
    const language = locale?.[1].toLowerCase()
    if (!locale || !language || !LANGUAGE_REGIONS[language]) {
        return null
    }
    const region = (locale[2] ?? LANGUAGE_REGIONS[language]).toUpperCase()
    const code =
        second === undefined ? REGION_CURRENCIES[region] : CURRENCY_CODE.test(second) ? second.toUpperCase() : null
    return code ? [`${language}-${region}`, code] : null
}

const CURRENCY_FORMATTER_CACHE_LIMIT = 256
const currencyFormatters = new Map<string, Intl.NumberFormat | null>()

const currencyFormatter = (first: unknown, second: unknown): Intl.NumberFormat | null => {
    const format = resolveCurrencyFormat(first, second)
    if (!format) {
        return null
    }
    const key = format.join(' ')
    let formatter = currencyFormatters.get(key)
    if (formatter === undefined) {
        try {
            formatter = new Intl.NumberFormat(format[0], { style: 'currency', currency: format[1] })
        } catch {
            formatter = null
        }
        if (currencyFormatters.size >= CURRENCY_FORMATTER_CACHE_LIMIT) {
            currencyFormatters.clear()
        }
        currencyFormatters.set(key, formatter)
    }
    return formatter
}

const formatCurrency = (value: unknown, first?: unknown, second?: unknown): unknown => {
    const amount = typeof value === 'number' ? value : typeof value === 'string' && value.trim() ? Number(value) : NaN
    if (!Number.isFinite(amount)) {
        return value
    }
    return currencyFormatter(first, second)?.format(amount) ?? value
}

class UnsubscribeUrlTag extends Tag {
    private readonly templates: Template[]

    constructor(token: TagToken, remainTokens: TopLevelToken[], liquid: Liquid) {
        super(token, remainTokens, liquid)
        this.templates = liquid.parse('{{ unsubscribe_url }}')
    }

    *render(ctx: Context, emitter: Emitter): Generator<unknown, void, unknown> {
        yield this.liquid.renderer.renderTemplates(this.templates, ctx, emitter)
    }
}

const createLiquid = (outputEscape: 'escape' | undefined): Liquid => {
    const liquid = new Liquid({
        outputEscape,
        templates: {},
        parseLimit: LIQUID_PARSE_LIMIT_CHARS,
        renderLimit: LIQUID_RENDER_LIMIT_MS,
        memoryLimit: LIQUID_MEMORY_LIMIT_UNITS,
    })
    for (const name of LIQUID_UNBOUNDED_FILTERS) {
        liquid.registerFilter(name, () => {
            throw new Error(`liquid filter ${name} is not supported`)
        })
    }
    liquid.registerFilter('currency', formatCurrency)
    liquid.registerTag('unsubscribe_url', UnsubscribeUrlTag)
    return liquid
}

export type LiquidRenderOptions = {
    escapeHtml?: boolean
}

export class LiquidRenderer {
    private static _liquid: Liquid | null = null
    private static _plainTextLiquid: Liquid | null = null

    private static get liquid(): Liquid {
        return (this._liquid ??= createLiquid('escape'))
    }

    private static get plainTextLiquid(): Liquid {
        return (this._plainTextLiquid ??= createLiquid(undefined))
    }

    static renderWithHogFunctionGlobals(
        template: string,
        globals: HogFunctionInvocationGlobalsWithInputs,
        budget: LiquidRenderBudget = new LiquidRenderBudget(),
        { escapeHtml = true }: LiquidRenderOptions = {}
    ): string {
        if (template.length > LIQUID_PARSE_LIMIT_CHARS) {
            throw new Error(`liquid parse length limit exceeded (${LIQUID_PARSE_LIMIT_CHARS} characters)`)
        }

        const isWarehouseRow = rowScopedTriggerTypeForEvent(globals.event?.event) !== null

        const context = {
            ...globals,
            now: new Date(),
            ...(isWarehouseRow ? { record: globals.event?.properties ?? {} } : {}),
        }

        const start = performance.now()
        try {
            const liquid = escapeHtml ? this.liquid : this.plainTextLiquid
            const result: string = liquid.parseAndRenderSync(decodeLiquidTags(template), context, {
                renderLimit: budget.remainingMs(),
            })
            budget.useOutput(result.length)
            return result
        } finally {
            budget.useTime(performance.now() - start)
        }
    }
}
