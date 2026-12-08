import {
    Context,
    Emitter,
    Liquid,
    Parser,
    Tag,
    TagToken,
    Template,
    TokenKind,
    Tokenizer,
    TopLevelToken,
} from 'liquidjs'
import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { rowScopedTriggerTypeForEvent } from '../schema/hogflow'
import { HogFunctionInvocationGlobalsWithInputs } from '../types'
import { deadlineRemainingMs, throwIfDeadlinePassed } from './deadline'

// Rendering is synchronous on shared multi-tenant workers, so an unbounded template would
// stall or OOM the whole process. These budgets make an over-budget template fail only its own invocation.
// Length is a weak proxy for render cost: real email bodies reach megabytes because a logo is inlined
// as a base64 data URI, while carrying only a handful of tags. Time and memory are what bound the work,
// so the length caps sit above the largest legitimate template rather than near the typical one.
const LIQUID_PARSE_LIMIT_CHARS = 5_000_000
// Charged only for values the template constructs (ranges, joins, padding, string filters), so literal
// passthrough of a large body is free and this still catches expansion.
const LIQUID_MEMORY_LIMIT_UNITS = 1_000_000
// Time and output are budgeted per invocation, not per template, because one invocation renders
// every string leaf of every liquid input and those leaves would otherwise each get a full budget.
export const LIQUID_RENDER_LIMIT_MS = 500
const LIQUID_OUTPUT_LIMIT_CHARS = 10_000_000

const LIQUID_TAG_CLOSERS: Record<string, string> = { '{': '}}', '%': '%}' }

// These filters evaluate a tenant-written expression once per array item and LiquidJS only checks
// the render deadline between template nodes, so one filter call can run unbounded. They are replaced
// with a throwing filter rather than unregistered, because an unknown filter silently acts as identity.
const LIQUID_UNBOUNDED_FILTERS = ['where_exp', 'find_exp', 'find_index_exp', 'reject_exp', 'group_by_exp']

export const EMAIL_BODY_TAG_LIMIT = 10_000
const LIQUID_TAG_CONTENT_LIMIT_CHARS = 200_000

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

export type LiquidCheckBudgetMode = 'off' | 'warn' | 'enforce'

export const liquidRenderCheckBudgetExceededTotal = new Counter({
    name: 'cdp_liquid_render_check_budget_exceeded_total',
    help: 'Number of Liquid template renders that exceeded the tag or tag-character budget',
    labelNames: ['mode'],
})
liquidRenderCheckBudgetExceededTotal.labels({ mode: 'warn' }).inc(0)
liquidRenderCheckBudgetExceededTotal.labels({ mode: 'enforce' }).inc(0)

export const liquidRenderCheckScanIncompleteTotal = new Counter({
    name: 'cdp_liquid_render_check_scan_incomplete_total',
    help: 'Number of optional warn-mode Liquid tag budget scans stopped early by their scan time cap',
    labelNames: ['mode'],
})
liquidRenderCheckScanIncompleteTotal.labels({ mode: 'warn' }).inc(0)

const LIQUID_WARN_SCAN_BUDGET_MS = 100
const LIQUID_WARN_SCAN_MIN_HEADROOM_MS = 50
const HTML_SCAN_CHUNK_CHARS = 65_536

const LIQUID_WARN_WINDOW_MS = 60_000
const LIQUID_WARN_MAX_KEYS = 1_024
const warnedInvalidLiquidBudgetModes = new Set<string>()
const liquidBudgetWarnedAt = new Map<string, number>()

const shouldLogLiquidBudgetWarning = (key: string, now: number = Date.now()): boolean => {
    const previous = liquidBudgetWarnedAt.get(key)
    if (previous !== undefined && now - previous < LIQUID_WARN_WINDOW_MS) {
        return false
    }
    if (liquidBudgetWarnedAt.size >= LIQUID_WARN_MAX_KEYS && !liquidBudgetWarnedAt.has(key)) {
        for (const [entryKey, timestamp] of liquidBudgetWarnedAt) {
            if (now - timestamp >= LIQUID_WARN_WINDOW_MS) {
                liquidBudgetWarnedAt.delete(entryKey)
            }
        }
        if (liquidBudgetWarnedAt.size >= LIQUID_WARN_MAX_KEYS) {
            const oldestKey = liquidBudgetWarnedAt.keys().next().value
            if (oldestKey !== undefined) {
                liquidBudgetWarnedAt.delete(oldestKey)
            }
        }
    }
    liquidBudgetWarnedAt.set(key, now)
    return true
}

const resolveLiquidCheckBudgetMode = (override?: LiquidCheckBudgetMode): LiquidCheckBudgetMode => {
    const raw = override ?? process.env.CDP_LIQUID_RENDER_CHECK_BUDGET_MODE
    const normalized = raw?.trim().toLowerCase()
    if (!normalized) {
        return 'warn'
    }
    if (normalized === 'off' || normalized === 'warn' || normalized === 'enforce') {
        return normalized
    }
    if (warnedInvalidLiquidBudgetModes.size < 32 && !warnedInvalidLiquidBudgetModes.has(raw!)) {
        warnedInvalidLiquidBudgetModes.add(raw!)
        logger.warn('Unrecognized CDP_LIQUID_RENDER_CHECK_BUDGET_MODE; falling back to warn', {
            rawValue: raw,
            fallbackMode: 'warn',
        })
    }
    return 'warn'
}

export class LiquidRenderBudget {
    private usedMs = 0
    private warnScanUsedMs = 0
    private outputChars = 0
    private checkBudget: LiquidCheckBudget | null = null
    private warnedCheckBudget = false

    constructor(private readonly deadline?: AbortSignal) {}

    hasDeadline(): boolean {
        return this.deadline !== undefined
    }

    remainingWarnScanMs(): number {
        return Math.max(0, LIQUID_WARN_SCAN_BUDGET_MS - this.warnScanUsedMs)
    }

    useWarnScanTime(ms: number): void {
        this.warnScanUsedMs += ms
    }

    chargeTemplateTags(decoded: string, checkRemainingMs?: () => number): void {
        this.checkBudget ??= new LiquidCheckBudget()
        this.checkBudget.chargeTags(decoded, checkRemainingMs)
    }

    consumeCheckBudgetWarning(): boolean {
        if (this.warnedCheckBudget) {
            return false
        }
        this.warnedCheckBudget = true
        return true
    }

    remainingMs(elapsedMs: number = 0): number {
        const ownMs = Math.max(0, LIQUID_RENDER_LIMIT_MS - this.usedMs - elapsedMs)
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
        .replace(/&amp;/g, '&') // NOTE: This should always be last
}

// The email editor saves every space in a link URL as %20, including the spaces inside a tag, so
// `{{ name | url_encode }}` arrives as `{{%20name%20|%20url_encode%20}}`. A quoted string keeps its %20,
// because there it is part of the value and a link needs it encoded.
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

// TRICKY: Unlayer replaces all liquid's elements like > for example with &gt;
// We need to decode these but _only_ for the liquid elements i.e. content within {{ }} or {% %}
// This is a single forward pass: a regex with a lazy `.*?` rescans to the end of the line for every
// unmatched opener, which is quadratic on tenant-controlled input.
const decodeLiquidTags = (template: string): string => {
    if (!template.includes('&') && !template.includes('%20')) {
        return template
    }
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

// The currency a locale implies when a template names only a locale, as in `currency: "en-GB"`.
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

// The languages a locale argument may name, with the region a bare language implies.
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

// Customer.io's `currency` takes `locale, code` (`"en", "EUR"`) or a locale alone (`"en-GB"`), and
// templates also pass a bare ISO code (`"USD"`), so all three forms resolve to a locale and a code.
// Arguments are checked against fixed patterns and tables, never parsed with Intl.Locale: a filter
// call runs to completion before the render deadline is checked, and exotic locale tags are slow to parse.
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

// Building a formatter costs far more than using one, so templates that repeat their arguments reuse it.
// Cleared when full, so tenant-chosen arguments can't grow it without bound.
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

// A value that isn't a number, or arguments that don't resolve, pass through unchanged, so a bad value
// stays visible instead of turning into "$0.00".
const formatCurrency = (value: unknown, first?: unknown, second?: unknown): unknown => {
    const amount = typeof value === 'number' ? value : typeof value === 'string' && value.trim() ? Number(value) : NaN
    if (!Number.isFinite(amount)) {
        return value
    }
    return currencyFormatter(first, second)?.format(amount) ?? value
}

// Customer.io templates write the unsubscribe link as a tag, `{% unsubscribe_url %}`, where we expose a
// variable. The tag renders `{{ unsubscribe_url }}`, so it gets the same escaping as the variable and
// renders empty when the send has no unsubscribe URL.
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

const extractPartialFilename = (args: string): string => {
    const trimmed = args.trimStart()
    if (trimmed.length === 0) {
        return ''
    }
    const first = trimmed[0]
    if (first === "'" || first === '"') {
        for (let i = 1; i < trimmed.length; i++) {
            if (trimmed[i] === '\\' && i + 1 < trimmed.length) {
                i += 1
                continue
            }
            if (trimmed[i] === first) {
                return trimmed.slice(0, i + 1)
            }
        }
        return trimmed
    }
    let i = 0
    while (i < trimmed.length) {
        if (trimmed.startsWith('{{', i)) {
            const close = findOutputTagEnd(trimmed, i, 2)
            i = close === -1 ? trimmed.length : close
            continue
        }
        if (trimmed.startsWith('{%', i)) {
            const close = trimmed.indexOf('%}', i + 2)
            i = close === -1 ? trimmed.length : close + 2
            continue
        }
        const ch = trimmed[i]
        if (ch === ',' || /\s/.test(ch)) {
            break
        }
        i += 1
    }
    return trimmed.slice(0, i)
}

const unescapeQuotedFilename = (quoted: string): string => {
    const quote = quoted[0]
    const inner = quoted.slice(1, -1)
    let out = ''
    for (let i = 0; i < inner.length; i++) {
        if (inner[i] === '\\' && i + 1 < inner.length && (inner[i + 1] === quote || inner[i + 1] === '\\')) {
            out += inner[i + 1]
            i += 1
            continue
        }
        out += inner[i]
    }
    return out
}

class UnsupportedPartialTag extends Tag {
    private readonly isNoopLayout: boolean
    private readonly templates: Template[]

    constructor(token: TagToken, remainTokens: TopLevelToken[], liquid: Liquid, parser: Parser) {
        super(token, remainTokens, liquid)
        const rawArgs = token.args
        const trimmedStart = rawArgs.replace(/^[\s\u00a0]+/, '')
        this.isNoopLayout = token.name === 'layout' && /^none(?:[\s\u00a0,]|$)/.test(trimmedStart)
        if (!this.isNoopLayout) {
            const filename = extractPartialFilename(rawArgs)
            if (filename.length === 0 || filename === ':') {
                throw new Error(`illegal file path for liquid tag ${token.name}`)
            }
            const first = filename[0]
            if (first === "'" || first === '"') {
                if (filename.length < 2 || filename.at(-1) !== first) {
                    throw new Error(`illegal file path for liquid tag ${token.name}`)
                }
                parser.parse(unescapeQuotedFilename(filename))
            } else {
                const fileTokens = [
                    ...new Tokenizer(filename, liquid.options.operators).readFileNameTemplate(liquid.options),
                ]
                if (fileTokens.length === 0) {
                    throw new Error(`illegal file path for liquid tag ${token.name}`)
                }
                parser.parseTokens([...fileTokens])
            }
        }
        this.templates = token.name === 'layout' ? parser.parseTokens(remainTokens) : []
    }

    *render(ctx: Context, emitter: Emitter): Generator<unknown, void, unknown> {
        if (this.isNoopLayout) {
            yield this.liquid.renderer.renderTemplates(this.templates, ctx, emitter)
            return
        }
        throw new Error(`liquid tag ${this.token.name} is not supported`)
    }
}

const createLiquid = (outputEscape: 'escape' | undefined): Liquid => {
    const liquid = new Liquid({
        outputEscape,
        // Render partials from an in-memory map only: this disables LiquidJS's filesystem-backed
        // partial loading, so user-controlled templates can't read local files via include/render/layout.
        templates: Object.create(null),
        dynamicPartials: false,
        parseLimit: LIQUID_PARSE_LIMIT_CHARS,
        renderLimit: LIQUID_RENDER_LIMIT_MS,
        memoryLimit: LIQUID_MEMORY_LIMIT_UNITS,
    })
    for (const name of LIQUID_UNBOUNDED_FILTERS) {
        liquid.registerFilter(name, () => {
            throw new Error(`liquid filter ${name} is not supported`)
        })
    }
    for (const name of PARTIAL_FILE_TAGS) {
        liquid.registerTag(name, UnsupportedPartialTag)
    }
    liquid.registerFilter('currency', formatCurrency)
    liquid.registerTag('unsubscribe_url', UnsubscribeUrlTag)
    return liquid
}

export type LiquidRenderOptions = {
    // Only for output that is never parsed as HTML, such as an email subject or its plain-text part.
    escapeHtml?: boolean
    checkBudgetMode?: LiquidCheckBudgetMode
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

    static parseOptions(): Liquid['options'] {
        return this.liquid.options
    }

    static parseDecoded(decoded: string): void {
        this.liquid.parse(decoded)
    }

    static parse(template: string): void {
        if (template.length > LIQUID_PARSE_LIMIT_CHARS) {
            throw new Error(`liquid parse length limit exceeded (${LIQUID_PARSE_LIMIT_CHARS} characters)`)
        }
        this.parseDecoded(decodeLiquidTags(template))
    }

    static renderWithHogFunctionGlobals(
        template: string,
        globals: HogFunctionInvocationGlobalsWithInputs,
        budget: LiquidRenderBudget = new LiquidRenderBudget(),
        { escapeHtml = true, checkBudgetMode }: LiquidRenderOptions = {}
    ): string {
        // Checked before decoding so the decoder never sees a string LiquidJS would reject anyway.
        if (template.length > LIQUID_PARSE_LIMIT_CHARS) {
            throw new Error(`liquid parse length limit exceeded (${LIQUID_PARSE_LIMIT_CHARS} characters)`)
        }

        const start = performance.now()
        let excludedWarnScanMs = 0
        const remainingAllowanceMs = (): number => budget.remainingMs(performance.now() - start - excludedWarnScanMs)
        try {
            if (remainingAllowanceMs() <= 0) {
                throw new Error('template render limit exceeded')
            }
            const decoded = decodeLiquidTags(template)
            if (remainingAllowanceMs() <= 0) {
                throw new Error('template render limit exceeded')
            }
            const resolvedBudgetMode = resolveLiquidCheckBudgetMode(checkBudgetMode)
            if (resolvedBudgetMode === 'warn') {
                const callerHeadroomMs = budget.hasDeadline()
                    ? 0
                    : remainingAllowanceMs() - LIQUID_WARN_SCAN_MIN_HEADROOM_MS
                const sharedAllowanceMs = Math.min(budget.remainingWarnScanMs(), callerHeadroomMs)
                if (sharedAllowanceMs <= 0) {
                    liquidRenderCheckScanIncompleteTotal.inc({ mode: 'warn' })
                } else {
                    const scanStart = performance.now()
                    const warnScanRemainingMs = (): number => sharedAllowanceMs - (performance.now() - scanStart)
                    try {
                        budget.chargeTemplateTags(decoded, warnScanRemainingMs)
                    } catch (error) {
                        if (error instanceof LiquidCheckBudgetExceeded) {
                            liquidRenderCheckBudgetExceededTotal.inc({ mode: 'warn' })
                            const warnKey = `warn:${globals.project?.id ?? 'unknown'}`
                            if (budget.consumeCheckBudgetWarning() && shouldLogLiquidBudgetWarning(warnKey)) {
                                logger.warn('Liquid template render exceeded check budget', {
                                    mode: 'warn',
                                    projectId: globals.project?.id,
                                })
                            }
                        } else if (error instanceof Error && error.message === 'template render limit exceeded') {
                            liquidRenderCheckScanIncompleteTotal.inc({ mode: 'warn' })
                        }
                    } finally {
                        const scanElapsedMs = Math.max(0, performance.now() - scanStart)
                        excludedWarnScanMs += scanElapsedMs
                        budget.useWarnScanTime(scanElapsedMs)
                    }
                }
            } else if (resolvedBudgetMode === 'enforce') {
                try {
                    budget.chargeTemplateTags(decoded, remainingAllowanceMs)
                } catch (error) {
                    if (error instanceof LiquidCheckBudgetExceeded) {
                        liquidRenderCheckBudgetExceededTotal.inc({ mode: 'enforce' })
                        const warnKey = `enforce:${globals.project?.id ?? 'unknown'}`
                        if (budget.consumeCheckBudgetWarning() && shouldLogLiquidBudgetWarning(warnKey)) {
                            logger.warn('Liquid template render exceeded check budget', {
                                mode: 'enforce',
                                projectId: globals.project?.id,
                            })
                        }
                    }
                    throw error
                }
            }

            // A warehouse row arrives under `event.properties`, and `record` is the alias the trigger
            // panel tells people to write. A hog-templated input gets that alias rewritten at save time,
            // but a liquid-templated input renders here, so the alias has to exist in the context.
            const isWarehouseRow = rowScopedTriggerTypeForEvent(globals.event?.event) !== null

            const context = {
                ...globals,
                now: new Date(),
                ...(isWarehouseRow ? { record: globals.event?.properties ?? {} } : {}),
            }

            if (remainingAllowanceMs() <= 0) {
                throw new Error('template render limit exceeded')
            }
            const liquid = escapeHtml ? this.liquid : this.plainTextLiquid
            const templates = liquid.parse(decoded)
            const renderLimit = remainingAllowanceMs()
            if (renderLimit <= 0) {
                throw new Error('template render limit exceeded')
            }
            const result: string = liquid.renderSync(templates, context, { renderLimit })
            // String length is O(1) on a V8 rope, so this rejects a huge result before anything flattens it.
            budget.useOutput(result.length)
            return result
        } finally {
            budget.useTime(Math.max(0, performance.now() - start - excludedWarnScanMs))
        }
    }
}

type LeafPath = { parent: LeafPath | null; key: string | number }

const PLAIN_KEY = /^[A-Za-z_$][\w$]*$/

const formatLeafPath = (node: LeafPath | null): string => {
    const segments: string[] = []
    for (let current = node; current; current = current.parent) {
        const { parent, key } = current
        if (typeof key === 'number') {
            segments.push(`[${key}]`)
        } else if (!PLAIN_KEY.test(key)) {
            segments.push(`['${key.replace(/['\\]/g, '\\$&')}']`)
        } else {
            segments.push(parent ? `.${key}` : key)
        }
    }
    return segments.reverse().join('')
}

const PARTIAL_FILE_TAGS = new Set(['include', 'render', 'layout'])

const findOutputTagEnd = (decoded: string, start: number, openLength: number): number => {
    let p = start + openLength
    const n = decoded.length
    while (p < n) {
        const ch = decoded[p]
        if (ch === '"' || ch === "'") {
            const quote = ch
            p++
            let escaped = false
            while (p < n) {
                const c = decoded[p++]
                if (c === quote && !escaped) {
                    break
                }
                if (escaped) {
                    escaped = false
                } else if (c === '\\') {
                    escaped = true
                }
            }
            continue
        }
        p++
        if (decoded[p - 2] === '}' && decoded[p - 1] === '}') {
            return p
        }
    }
    return -1
}

export class LiquidCheckBudgetExceeded extends Error {}

export class LiquidCheckBudget {
    private chars = LIQUID_PARSE_LIMIT_CHARS
    private nodes = 100_000
    private tags = EMAIL_BODY_TAG_LIMIT
    private tagChars = LIQUID_TAG_CONTENT_LIMIT_CHARS

    charge(value: unknown): void {
        this.nodes -= 1
        if (typeof value === 'string' && value.length <= LIQUID_PARSE_LIMIT_CHARS) {
            this.chars -= value.length
        }
        if (this.nodes < 0 || this.chars < 0) {
            throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
        }
    }

    private chargeFailedTag(): void {
        this.tags -= 1
        if (this.tags < 0) {
            throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
        }
    }

    private enqueuePartialFile(tagToken: TagToken, options: Liquid['options'], pendingTemplates: string[]): void {
        const filename = extractPartialFilename(tagToken.args)
        const content =
            (filename[0] === "'" || filename[0] === '"') && filename.length >= 2 && filename.at(-1) === filename[0]
                ? unescapeQuotedFilename(filename)
                : filename
        if (!content.includes(options.outputDelimiterLeft) && !content.includes(options.tagDelimiterLeft)) {
            return
        }
        pendingTemplates.push(content)
    }

    private chargeLiquidBlock(
        initialToken: TagToken,
        options: Liquid['options'],
        pendingTemplates: string[],
        checkRemainingMs?: () => number
    ): void {
        const pending: TagToken[] = [initialToken]
        let steps = 0
        while (pending.length > 0) {
            const tokenizer = pending.pop()!.tokenizer
            let skippedBlock: 'comment' | 'raw' | null = null
            while (!tokenizer.end()) {
                steps += 1
                if ((steps & 127) === 0 && checkRemainingMs && checkRemainingMs() <= 0) {
                    throw new Error('template render limit exceeded')
                }
                let statement
                try {
                    statement = tokenizer.readLiquidTagToken(options)
                } catch (error) {
                    this.chargeFailedTag()
                    throw error
                }
                if (!statement) {
                    break
                }
                this.tags -= 1
                if (this.tags < 0) {
                    throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
                }
                if (skippedBlock !== null) {
                    if (statement.name === `end${skippedBlock}`) {
                        skippedBlock = null
                    }
                    continue
                }
                if (statement.name === 'comment' || statement.name === 'raw') {
                    skippedBlock = statement.name
                } else if (statement.name === 'liquid') {
                    this.tagChars -= statement.args.length
                    if (this.tagChars < 0) {
                        throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
                    }
                    pending.push(statement)
                } else if (PARTIAL_FILE_TAGS.has(statement.name)) {
                    this.enqueuePartialFile(statement, options, pendingTemplates)
                }
            }
        }
    }

    chargeTags(initialDecoded: string, checkRemainingMs?: () => number): void {
        const options = LiquidRenderer.parseOptions()
        const pendingTemplates: string[] = [initialDecoded]
        let steps = 0
        while (pendingTemplates.length > 0) {
            const decoded = pendingTemplates.pop()!
            const tokenizer = new Tokenizer(decoded, options.operators)
            let inComment = false
            let inRaw = false
            while (!tokenizer.end()) {
                steps += 1
                if ((steps & 127) === 0 && checkRemainingMs && checkRemainingMs() <= 0) {
                    throw new Error('template render limit exceeded')
                }
                if (decoded[tokenizer.p] !== '{') {
                    const nextBrace = decoded.indexOf('{', tokenizer.p)
                    const htmlEnd = nextBrace === -1 ? decoded.length : nextBrace
                    while (tokenizer.p < htmlEnd) {
                        tokenizer.p = Math.min(htmlEnd, tokenizer.p + HTML_SCAN_CHUNK_CHARS)
                        if (checkRemainingMs && checkRemainingMs() <= 0) {
                            throw new Error('template render limit exceeded')
                        }
                    }
                    continue
                }
                if (!inRaw) {
                    if (decoded.startsWith(options.outputDelimiterLeft, tokenizer.p)) {
                        const outputEnd = findOutputTagEnd(decoded, tokenizer.p, options.outputDelimiterLeft.length)
                        if (outputEnd === -1) {
                            this.chargeFailedTag()
                            throw tokenizer.error(`output ${tokenizer.snapshot(tokenizer.p)} not closed`, tokenizer.p)
                        }
                        if (outputEnd - tokenizer.p > this.tagChars) {
                            throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
                        }
                    } else if (decoded.startsWith(options.tagDelimiterLeft, tokenizer.p)) {
                        const tagClose = decoded.indexOf(options.tagDelimiterRight, tokenizer.p + 1)
                        if (
                            tagClose !== -1 &&
                            tagClose + options.tagDelimiterRight.length - tokenizer.p > this.tagChars
                        ) {
                            throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
                        }
                    }
                }
                let token
                try {
                    token = tokenizer.readTopLevelToken(options)
                } catch (error) {
                    this.chargeFailedTag()
                    throw error
                }
                if (token.kind === TokenKind.HTML) {
                    continue
                }
                this.tags -= 1
                this.tagChars -= token.end - token.begin
                if (this.tags < 0 || this.tagChars < 0) {
                    throw new LiquidCheckBudgetExceeded('liquid check budget exceeded')
                }
                if (token.kind === TokenKind.Tag) {
                    const tagToken = token as TagToken
                    if (tagToken.name === 'raw') {
                        inRaw = true
                    } else if (tagToken.name === 'endraw') {
                        inRaw = false
                    } else if (tagToken.name === 'comment') {
                        inComment = true
                    } else if (tagToken.name === 'endcomment') {
                        inComment = false
                    } else if (!inComment) {
                        if (tagToken.name === 'liquid') {
                            this.chargeLiquidBlock(tagToken, options, pendingTemplates, checkRemainingMs)
                        } else if (PARTIAL_FILE_TAGS.has(tagToken.name)) {
                            this.enqueuePartialFile(tagToken, options, pendingTemplates)
                        }
                    }
                }
            }
        }
        if (checkRemainingMs && checkRemainingMs() <= 0) {
            throw new Error('template render limit exceeded')
        }
    }
}

type WalkFrame =
    | { kind: 'array'; value: readonly unknown[]; index: number; path: LeafPath | null }
    | { kind: 'object'; value: Record<string, unknown>; keys: Generator<string>; path: LeafPath | null }

function* ownKeys(record: Record<string, unknown>): Generator<string> {
    for (const key in record) {
        if (Object.hasOwn(record, key)) {
            yield key
        }
    }
}

const formatTemplateError = (path: LeafPath | null, message: string): string =>
    path ? `Liquid template error at "${formatLeafPath(path)}": ${message}` : `Liquid template error: ${message}`

export const findLiquidTemplateError = (
    root: unknown,
    budget: LiquidCheckBudget = new LiquidCheckBudget()
): string | undefined => {
    const frames: WalkFrame[] = []

    const visit = (value: unknown, path: LeafPath | null): string | undefined => {
        budget.charge(value)
        if (typeof value === 'string') {
            if (value.length > LIQUID_PARSE_LIMIT_CHARS) {
                return formatTemplateError(
                    path,
                    `liquid parse length limit exceeded (${LIQUID_PARSE_LIMIT_CHARS} characters)`
                )
            }
            const decoded = decodeLiquidTags(value)
            try {
                budget.chargeTags(decoded)
                LiquidRenderer.parseDecoded(decoded)
            } catch (error) {
                if (error instanceof LiquidCheckBudgetExceeded) {
                    throw error
                }
                const message = error instanceof Error ? error.message : String(error)
                return formatTemplateError(path, message)
            }
            return undefined
        }
        if (Array.isArray(value)) {
            frames.push({ kind: 'array', value, index: 0, path })
        } else if (value !== null && typeof value === 'object') {
            const record = value as Record<string, unknown>
            frames.push({ kind: 'object', value: record, keys: ownKeys(record), path })
        }
        return undefined
    }

    let error = visit(root, null)
    while (!error && frames.length > 0) {
        const frame = frames[frames.length - 1]
        if (frame.kind === 'array') {
            if (frame.index >= frame.value.length) {
                frames.pop()
                continue
            }
            const index = frame.index++
            error = visit(frame.value[index], { parent: frame.path, key: index })
        } else {
            const next = frame.keys.next()
            if (next.done) {
                frames.pop()
                continue
            }
            const key = next.value
            error = visit(frame.value[key], { parent: frame.path, key })
        }
    }
    return error
}
