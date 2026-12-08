// Lazy load liquid library
import { Context, Emitter, Liquid, Output, Parser, Tag, TagToken, Template, TokenKind, TopLevelToken } from 'liquidjs'

const LIQUID_TAG_CLOSERS: Record<string, string> = { '{': '}}', '%': '%}' }

// Copy of the currency filter in nodejs/src/cdp/utils/liquid.ts, so previews format money the way sends do.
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
            formatter = new Intl.NumberFormat(format[0], {
                style: 'currency',
                currency: format[1],
            })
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

// Copy of the tag in nodejs/src/cdp/utils/liquid.ts, so the editor accepts what the worker sends.
// Customer.io templates write the unsubscribe link as a tag, `{% unsubscribe_url %}`, where we expose a
// variable. The tag renders `{{ unsubscribe_url }}`, so it gets the same escaping as the variable and
// renders empty when the send has no unsubscribe URL.
// liquidjs 10.27.0's own strip_html never returns on input such as 'a<' (GHSA-m7fp-h3p4-hr49), and previews render
// as the page draws, so a saved template could freeze every viewer's tab. This drops the same blocks as Liquid's
// filter in one pass: a closer that a search does not find is never searched for again, so no input makes it slow.
const STRIPPED_BLOCKS: [opener: string, closer: string][] = [
    ['<!--', '-->'],
    ['<script', '</script>'],
    ['<style', '</style>'],
]

const STRIP_HTML_INPUT_LIMIT = 10_000_000

function stripHtml(value: unknown): string {
    const parts = Array.isArray(value) ? value.map(String) : [String(value ?? '')]
    // Joining is the one allocation here that the template's memory budget does not see.
    if (parts.reduce((total, part) => total + part.length, 0) > STRIP_HTML_INPUT_LIMIT) {
        throw new Error('strip_html input is too large')
    }
    const text = parts.join('')
    // ASCII only, so every offset in `lower` points at the same character in `text`.
    const lower = text.replace(/[A-Z]/g, (char) => char.toLowerCase())
    const missingClosers = new Set<string>()
    let out = ''
    let cursor = 0
    while (cursor < text.length) {
        const open = text.indexOf('<', cursor)
        if (open === -1) {
            break
        }
        let end = -1
        const block = STRIPPED_BLOCKS.find(
            ([opener, closer]) => !missingClosers.has(closer) && lower.startsWith(opener, open)
        )
        if (block) {
            const close = lower.indexOf(block[1], open + block[0].length)
            if (close === -1) {
                missingClosers.add(block[1])
            } else {
                end = close + block[1].length
            }
        }
        if (end === -1) {
            const close = text.indexOf('>', open)
            if (close === -1) {
                break
            }
            end = close + 1
        }
        out += text.slice(cursor, open)
        cursor = end
    }
    return out + text.slice(cursor)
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

class UnsupportedPartialTag extends Tag {
    private readonly isLayoutNone: boolean
    private readonly templates: Template[]

    constructor(token: TagToken, remainTokens: TopLevelToken[], liquid: Liquid, parser: Parser) {
        super(token, remainTokens, liquid)
        this.tokenizer.skipBlank()
        const fileTokens = [...this.tokenizer.readFileNameTemplate(liquid.options)]
        if (fileTokens.length === 0) {
            throw new Error(`illegal file path for liquid tag ${token.name}`)
        }
        const firstText = fileTokens[0].kind === TokenKind.HTML ? fileTokens[0].getText() : ''
        this.isLayoutNone = token.name === 'layout' && fileTokens.length === 1 && firstText === 'none'
        if (!this.isLayoutNone && fileTokens.length === 1 && firstText === ':') {
            throw new Error(`illegal file path for liquid tag ${token.name}`)
        }
        parser.parseTokens([...fileTokens])
        this.templates = token.name === 'layout' ? parser.parseTokens(remainTokens) : []
    }

    *render(ctx: Context, emitter: Emitter): Generator<unknown, void, unknown> {
        if (this.isLayoutNone) {
            yield this.liquid.renderer.renderTemplates(this.templates, ctx, emitter)
            return
        }
        throw new Error(`liquid tag ${this.token.name} is not supported`)
    }
}

// NOTE: This should be moved to common package but currently is a copy of nodejs/src/cdp/utils/liquid.ts
// The worker's EMAIL_BODY_TAG_LIMIT, from nodejs/src/cdp/utils/liquid.ts.
const MARKED_OUTPUT_LIMIT = 10_000
// Only a lookup can be a missing value, and a lookup costs a property walk rather than an expression's work.
const VARIABLE_PATH = /^[A-Za-z_][\w-]*(?:\.[\w-]+|\[(?:'[^']*'|"[^"]*"|\d+)\])*$/

export class LiquidRenderer {
    private static _liquid: Liquid | null = null
    private static _plainTextLiquid: Liquid | null = null

    private static get liquid(): Liquid {
        return (this._liquid ??= this.createLiquid('escape'))
    }

    // Plain-text fields, such as a subject, render without html escaping, as the worker renders them.
    private static get plainTextLiquid(): Liquid {
        return (this._plainTextLiquid ??= this.createLiquid(undefined))
    }

    private static createLiquid(outputEscape: 'escape' | undefined): Liquid {
        const liquid = new Liquid({
            outputEscape,
            // Render partials from an in-memory map only: this disables LiquidJS's filesystem-backed
            // partial loading, so user-controlled templates can't read local files via include/render/layout.
            templates: Object.create(null),
            dynamicPartials: false,
            // Previews render while the page draws, so a runaway loop must fail fast instead of freezing the tab.
            // The worker's budgets, from nodejs/src/cdp/utils/liquid.ts.
            parseLimit: 5_000_000,
            renderLimit: 500,
            memoryLimit: 1_000_000,
        })
        liquid.registerFilter('currency', formatCurrency)
        liquid.registerFilter('strip_html', stripHtml)
        // The worker refuses these, because each runs a tenant expression per item without a deadline check.
        for (const name of ['where_exp', 'find_exp', 'find_index_exp', 'reject_exp', 'group_by_exp']) {
            liquid.registerFilter(name, () => {
                throw new Error(`liquid filter ${name} is not supported`)
            })
        }
        for (const name of ['include', 'render', 'layout']) {
            liquid.registerTag(name, UnsupportedPartialTag)
        }
        liquid.registerTag('unsubscribe_url', UnsubscribeUrlTag)
        return liquid
    }

    private static decodeEntities(source: string): string {
        return source
            .replace(/&lt;/g, '<')
            .replace(/&gt;/g, '>')
            .replace(/&quot;/g, '"')
            .replace(/&#x27;/g, "'")
            .replace(/&amp;/g, '&') // NOTE: This should always be last
    }

    // The email editor saves every space in a link URL as %20, including the spaces inside a tag, so
    // `{{ name | url_encode }}` arrives as `{{%20name%20|%20url_encode%20}}`. A quoted string keeps its %20,
    // because there it is part of the value and a link needs it encoded.
    private static decodeEncodedSpaces(tag: string): string {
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
    // Copy of decodeLiquidTags in nodejs/src/cdp/utils/liquid.ts: a single forward pass, so a tag can span
    // lines without a regex rescanning the rest of the template for every unclosed opener.
    private static decode(template: string): string {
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
            out +=
                template.slice(cursor, open) +
                this.decodeEncodedSpaces(this.decodeEntities(template.slice(open, close + 2)))
            cursor = close + 2
        }

        return out + template.slice(cursor)
    }

    public static parse(template: string): Template[] {
        return this.liquid.parse(this.decode(template))
    }

    /** Mirrors what the worker renders at send time. Throws on an unparseable template. */
    public static render(template: string, context: Record<string, any>): string {
        return this.liquid.parseAndRenderSync(this.decode(template), context)
    }

    /**
     * Takes the expression as it appears in the template, so it decodes the editor's escaping first.
     */
    public static resolves(expression: string, context: Record<string, any>): boolean {
        return this.resolvesDecoded(this.decodeEntities(expression), context)
    }

    private static resolvesDecoded(expression: string, context: Record<string, any>): boolean {
        try {
            const value = this.liquid.evalValueSync(expression, context)
            return value !== undefined && value !== null
        } catch {
            return false
        }
    }

    // Every output tag in source order, including those inside `if`, `case`, `for` and other blocks. Blocks keep
    // their children in arrays of templates, or in branches that each hold one.
    // Names the template binds itself, such as a `for` loop's item or an `assign` target. Their values only exist
    // while the template runs, so checking them against the context would wrongly report them missing.
    private static readonly LOOP_GLOBALS = ['forloop', 'tablerowloop']

    private static outputsOf(templates: unknown[]): {
        outputs: Output[]
        locals: Set<string>
    } {
        const found: Output[] = []
        const locals = new Set<string>(this.LOOP_GLOBALS)
        const visit = (nodes: unknown[]): void => {
            for (const node of nodes) {
                if (node instanceof Tag) {
                    const { key, variable } = node as unknown as {
                        key?: unknown
                        variable?: unknown
                    }
                    for (const name of [key, variable]) {
                        if (typeof name === 'string') {
                            locals.add(name)
                        }
                    }
                }
                if (node instanceof Output) {
                    found.push(node)
                } else if (
                    node instanceof Tag ||
                    (node && Array.isArray((node as { templates?: unknown }).templates))
                ) {
                    for (const [key, value] of Object.entries(node as object)) {
                        if (key !== 'liquid' && Array.isArray(value)) {
                            visit(value)
                        }
                    }
                }
            }
        }
        visit(templates)
        return {
            outputs: found.sort((a, b) => (a.token as any).begin - (b.token as any).begin),
            locals,
        }
    }

    /**
     * Render, but leave an output tag whose expression resolves to nothing as its own source text
     * instead of the empty string a plain render produces, so a reader sees which variables are
     * missing rather than a blank space.
     *
     * An expression carrying a filter renders normally, because the filter may be the fallback
     * (`| default:`), so an undefined value there is not necessarily a gap.
     *
     * Additive to the worker's copy of this class, which only ever renders the real thing.
     */
    public static renderKeepingUnresolved(
        template: string,
        context: Record<string, any>,
        markUnresolved: (source: string) => string = (source) => source,
        plainText = false
    ): string {
        const decoded = this.decode(template)
        let marked = ''
        let cursor = 0
        const { outputs, locals } = this.outputsOf(this.liquid.parse(decoded))
        // Each output costs a lookup outside the render budget, so past the worker's tag limit nothing is marked.
        for (const node of outputs.length > MARKED_OUTPUT_LIMIT ? [] : outputs) {
            const { begin, end, content } = node.token as unknown as {
                begin: number
                end: number
                content: string
            }
            const expression = content.trim()
            const root = expression.split(/[.[\s]/)[0]
            if (!VARIABLE_PATH.test(expression) || locals.has(root) || this.resolvesDecoded(expression, context)) {
                continue
            }
            marked += `${decoded.slice(cursor, begin)}{% raw %}${markUnresolved(decoded.slice(begin, end))}{% endraw %}`
            cursor = end
        }
        // `marked` is already decoded, so render it without a second pass.
        const liquid = plainText ? this.plainTextLiquid : this.liquid
        return liquid.parseAndRenderSync(marked + decoded.slice(cursor), context)
    }
}
