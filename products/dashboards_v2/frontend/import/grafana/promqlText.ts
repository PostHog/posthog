/**
 * Small PromQL and LogQL text tools for the importers. Not a parser: it knows strings, identifiers, selectors and
 * brackets, which is enough to find metric names and make the few edits an import needs without touching the rest.
 * The rules match the metrics product's importer (`products/metrics/backend/dashboard_import/promql_text.py`).
 */

const TOKEN =
    /(\s+|#[^\n]*)|("(?:\\.|[^"\\]|\\$)*(?:"|$)|'(?:\\.|[^'\\]|\\$)*(?:'|$)|`[^`]*(?:`|$))|((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[a-zA-Z]*)|([a-zA-Z_:][a-zA-Z0-9_:]*)|(\$\{[^{}]*\}|\$[a-zA-Z_]\w*|\[\[\w+\]\])|(=~|!~|!=|==|>=|<=|.)/gs

type TokenKind = 'space' | 'string' | 'number' | 'ident' | 'variable' | 'punct'
interface Token {
    kind: TokenKind
    text: string
    start: number
    end: number
}

const KINDS: TokenKind[] = ['space', 'string', 'number', 'ident', 'variable', 'punct']

function tokenize(expr: string): Token[] {
    return [...expr.matchAll(TOKEN)].map((match) => ({
        kind: KINDS[match.slice(1).findIndex((group) => group !== undefined)],
        text: match[0],
        start: match.index,
        end: match.index + match[0].length,
    }))
}

export const AGGREGATORS = new Set([
    'sum',
    'avg',
    'count',
    'min',
    'max',
    'stddev',
    'stdvar',
    'topk',
    'bottomk',
    'quantile',
    'count_values',
    'group',
    'limitk',
    'limit_ratio',
])
const GROUPING = new Set(['by', 'without', 'on', 'ignoring', 'group_left', 'group_right'])
export const KEYWORDS = new Set([...GROUPING, 'bool', 'and', 'or', 'unless', 'offset', 'atan2', 'inf', 'nan'])

function closingIndex(tokens: Token[], open: number, opener: string, closer: string): number {
    let depth = 0
    for (let index = open; index < tokens.length; index++) {
        if (tokens[index].kind !== 'punct') {
            continue
        }
        if (tokens[index].text === opener) {
            depth++
        } else if (tokens[index].text === closer && --depth === 0) {
            return index
        }
    }
    return tokens.length - 1
}

function unquote(literal: string): string {
    const body = literal.slice(1, -1)
    return literal.startsWith('`') ? body : body.replace(/\\(.)/gs, '$1')
}

function selectorElements(tokens: Token[]): Token[][] {
    const elements: Token[][] = [[]]
    for (const token of tokens) {
        if (token.kind === 'punct' && token.text === ',') {
            elements.push([])
        } else {
            elements[elements.length - 1].push(token)
        }
    }
    return elements.filter((element) => element.length > 0)
}

function selectorMetricName(element: Token[]): string | undefined {
    // A quoted name on its own is the UTF-8 selector form for a dotted OTel name: {"http.server.duration"}.
    if (element.length === 1 && element[0].kind === 'string') {
        return unquote(element[0].text)
    }
    if (
        element.length === 3 &&
        (element[0].kind === 'ident' || element[0].kind === 'string') &&
        element[1].text === '=' &&
        element[2].kind === 'string'
    ) {
        const label = element[0].kind === 'ident' ? element[0].text : unquote(element[0].text)
        return label === '__name__' ? unquote(element[2].text) : undefined
    }
    return undefined
}

export function promqlMetrics(expr: string): string[] {
    const tokens = tokenize(expr).filter((token) => token.kind !== 'space')
    const names: string[] = []
    for (let index = 0; index < tokens.length; index++) {
        const token = tokens[index]
        if (token.kind === 'punct' && token.text === '[') {
            index = closingIndex(tokens, index, '[', ']')
            continue
        }
        if (token.kind === 'punct' && token.text === '{') {
            const end = closingIndex(tokens, index, '{', '}')
            for (const element of selectorElements(tokens.slice(index + 1, end))) {
                const name = selectorMetricName(element)
                if (name) {
                    names.push(name)
                }
            }
            index = end
            continue
        }
        if (token.kind !== 'ident') {
            continue
        }
        const calls = tokens[index + 1]?.kind === 'punct' && tokens[index + 1].text === '('
        const lowered = token.text.toLowerCase()
        if (GROUPING.has(lowered) && calls) {
            // The label list of `by (...)` holds labels, not metrics.
            index = closingIndex(tokens, index + 1, '(', ')')
            continue
        }
        if (!calls && !AGGREGATORS.has(lowered) && !KEYWORDS.has(lowered)) {
            names.push(token.text)
        }
    }
    return [...new Set(names)]
}

const STEP_WINDOW = /^\$\{?__(rate_interval|interval|auto)\}?$/

/**
 * Removes `[$__rate_interval]` and `[$__interval]` windows. Grafana fills these per panel; PostHog's PromQL runner
 * reads a range function without a window over the query step, which is what they stand for.
 */
export function stripStepWindows(expr: string): string {
    const tokens = tokenize(expr)
    let out = ''
    let kept = 0
    let open = -1
    for (let index = 0; index < tokens.length; index++) {
        if (tokens[index].text === '[') {
            open = index
        } else if (tokens[index].text === ']' && open >= 0) {
            const inner = expr.slice(tokens[open].end, tokens[index].start).trim()
            if (STEP_WINDOW.test(inner)) {
                out += expr.slice(kept, tokens[open].start)
                kept = tokens[index].end
            }
            open = -1
        }
    }
    return out + expr.slice(kept)
}

export function fixLogqlWindows(expr: string, window: string): { text: string; replaced: boolean } {
    let replaced = false
    const text = expr.replace(/\[\s*(\$\{?__(?:rate_interval|interval|auto|range)\}?)\s*\]/g, () => {
        replaced = true
        return `[${window}]`
    })
    return { text, replaced }
}

const VARIABLE_REFERENCE = /\$\{(\w+)(?::\w+)?\}|\$(\w+)|\[\[(\w+)\]\]/g

/** Stops filling once the text would pass `maxLength`, and says so, so a huge expansion is never built. */
export function fillVariables(
    expr: string,
    values: Map<string, string>,
    maxLength = Infinity
): { text: string; unfilled: string[]; overflow: boolean } {
    const unfilled = new Set<string>()
    let length = expr.length
    let overflow = false
    const text = expr.replace(VARIABLE_REFERENCE, (match, braced?: string, bare?: string, old?: string) => {
        const name = braced ?? bare ?? old ?? ''
        if (name.startsWith('__')) {
            return match
        }
        const value = values.get(name)
        if (value === undefined) {
            unfilled.add(name)
            return match
        }
        if (overflow || length + value.length - match.length > maxLength) {
            overflow = true
            return match
        }
        length += value.length - match.length
        return value
    })
    return { text, unfilled: [...unfilled], overflow }
}

/**
 * MetricsQL functions Grafana boards on VictoriaMetrics use that PromQL has no equivalent for. They go as written,
 * since PostHog's engine runs some of them; the report names them so a person can check the tile.
 */
const METRICSQL_ONLY = new Set([
    'quantiles',
    'histogram_quantiles',
    'range_quantile',
    'range_median',
    'range_avg',
    'range_max',
    'range_min',
    'range_sum',
    'running_sum',
    'running_avg',
    'keep_last_value',
    'label_set',
    'label_del',
    'label_keep',
    'limit_offset',
    'union',
    'aggr_over_time',
    'rollup',
    'rollup_rate',
    'share_le_over_time',
    'share_gt_over_time',
    'count_le_over_time',
    'median_over_time',
    'distinct_over_time',
    'increase_pure',
    'outliersk',
])

export function metricsqlFunctions(expr: string): string[] {
    const tokens = tokenize(expr).filter((token) => token.kind !== 'space')
    const found = tokens
        .filter((token, index) => token.kind === 'ident' && tokens[index + 1]?.text === '(')
        .map((token) => token.text.toLowerCase())
        .filter((name) => METRICSQL_ONLY.has(name))
    return [...new Set(found)]
}

// A selector, with any quoted values inside it, so a label matcher such as `status!="200"` isn't read as a line filter.
const SELECTOR = /\{(?:[^{}"`]|"(?:\\.|[^"\\])*"|`[^`]*`)*\}/g

export function looksLikeLogql(expr: string): boolean {
    const outside = expr.replace(SELECTOR, '{}')
    return /\|=|\|~|(!=|!~)\s*["`]|\|\s*(json|logfmt|line_format|pattern|regexp|unwrap)\b|(count|bytes|rate)_over_time\s*\(\s*\{/.test(
        outside
    )
}

const LOKI_LABELS: Record<string, string> = {
    namespace: 'k8s.namespace.name',
    pod: 'k8s.pod.name',
    container: 'k8s.container.name',
    node: 'k8s.node.name',
    cluster: 'k8s.cluster.name',
    app: 'service_name',
    service: 'service_name',
}

// String literals come first in each pattern, so a line filter such as `|= "by (pod)"` is kept as written.
// An unclosed quote runs to the end, so a failed match isn't retried from every later quote.
const STRING_LITERAL = '"(?:\\\\.|[^"\\\\]|\\\\$)*(?:"|$)|`[^`]*(?:`|$)'

export function rewriteLogql(expr: string): string {
    const to = (label: string): string => (Object.hasOwn(LOKI_LABELS, label) ? LOKI_LABELS[label] : label)
    return expr
        .replace(
            new RegExp(`(${STRING_LITERAL})|\\{([^{}"]*(?:"(?:[^"\\\\]|\\\\.)*"[^{}"]*)*)\\}`, 'g'),
            (match, literal: string | undefined, body: string) =>
                literal !== undefined || !/^\s*[A-Za-z_]\w*\s*(=~|!~|!=|=)/.test(body)
                    ? match
                    : `{${body.replace(
                          /(^|,)(\s*)([A-Za-z_]\w*)(\s*)(?==~|!~|!=|=)/g,
                          (_m, sep: string, space: string, label: string, after: string) =>
                              `${sep}${space}${to(label)}${after}`
                      )}}`
        )
        .replace(
            new RegExp(`(${STRING_LITERAL})|\\b(by|without)\\s*\\(([^()"\`]*)\\)`, 'g'),
            (match, literal: string | undefined, keyword: string, list: string) =>
                literal !== undefined
                    ? match
                    : `${keyword} (${list
                          .split(',')
                          .map((label) => to(label.trim()))
                          .filter(Boolean)
                          .join(', ')})`
        )
}

export function logqlLegend(legend: string): string {
    return legend.replace(/\{\{\s*(\w+)\s*\}\}/g, (match, label: string) =>
        Object.hasOwn(LOKI_LABELS, label) ? `{{${LOKI_LABELS[label]}}}` : match
    )
}

export function logqlStreams(expr: string): string[] {
    return [...new Set(expr.match(/\{[^{}]*\}/g) ?? [])]
}
