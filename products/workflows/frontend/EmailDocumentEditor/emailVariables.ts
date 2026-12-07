import type { JSONContent } from '@tiptap/core'

export const EMAIL_LIQUID_OUTPUT = /\{\{([\s\S]*?)\}\}/

export interface ParsedLiquidOutput {
    expression: string
    fallback: string
}

/** Splits `name | default: 'x'` so a chip can show and edit its fallback. Other filters stay part of the expression. */
export function parseLiquidOutput(inner: string): ParsedLiquidOutput {
    const match = inner.match(/^([\s\S]*?)\s*\|\s*default:\s*(['"])((?:\\.|(?!\2)[^\\])*)\2\s*$/)
    if (!match) {
        return { expression: inner.trim(), fallback: '' }
    }
    return { expression: match[1].trim(), fallback: match[3].replace(/\\(['"\\])/g, '$1') }
}

/** The path a Liquid expression reads, in dotted form: `person.properties['a b'] | upcase` becomes `person.properties.a b`. */
export function variablePath(expression: string): string {
    return expression
        .split('|')[0]
        .trim()
        .replace(/\[\s*['"]([^'"]*)['"]\s*\]/g, '.$1')
}

export interface EmailVariableOption {
    label: string
    expression: string
    group: string
}

export interface EmailVariableContext {
    transactional: boolean
    /** Null until the definitions have loaded, so nothing is flagged while they're on their way. */
    personProperties: string[] | null
    extra: string[]
}

const ALWAYS_KNOWN = new Set(['unsubscribe_url', 'unsubscribe_url_one_click'])
const OPEN_ROOTS = ['event', 'groups', 'project', 'source', 'inputs', 'person']

/** The reason a variable won't resolve when the email is sent, or null when it looks fine. */
export function undefinedVariableReason(
    expression: string,
    fallback: string,
    context: EmailVariableContext
): string | null {
    const path = variablePath(expression)
    if (fallback || ALWAYS_KNOWN.has(path) || expression.includes('default:')) {
        return null
    }
    const root = path.split('.')[0]
    if (context.transactional) {
        return root === 'variables' ? null : `Transactional emails only read variables, so ${path} will be empty.`
    }
    if (root === 'variables') {
        return `${path} only exists in transactional emails, so it will be empty here.`
    }
    if (path.startsWith('person.properties.')) {
        const property = path.slice('person.properties.'.length)
        if (context.personProperties && !context.personProperties.includes(property)) {
            return `No person has the property ${property} yet, so it will be empty unless you add a fallback.`
        }
        return null
    }
    if (OPEN_ROOTS.includes(root) || context.extra.includes(root)) {
        return null
    }
    return `${path} isn't a variable this email can read, so it will be empty.`
}

export function variableOptions(mergeTags: Record<string, any> | undefined | null): EmailVariableOption[] {
    const options = Object.values(mergeTags ?? {}).flatMap((tag: any) => {
        const match = typeof tag?.value === 'string' ? tag.value.match(EMAIL_LIQUID_OUTPUT) : null
        if (!match) {
            return []
        }
        const expression = match[1].trim()
        const group = expression.startsWith('unsubscribe')
            ? 'Unsubscribe'
            : expression.startsWith('variables.')
              ? 'Variables'
              : 'Person properties'
        return [{ label: String(tag.name ?? expression), expression, group }]
    })
    // Properties people set come before the many that SDKs add on their own, like $initial_utm_source.
    return [
        ...options.filter((option) => !option.label.startsWith('$')),
        ...options.filter((option) => option.label.startsWith('$')),
    ]
}

/** Liquid for workflow emails. A destination's email is a Hog template, where Liquid's {{ }} fails to compile. */
export type EmailVariableSyntax = 'liquid' | 'hog'

function hogVariable(node: JSONContent): string {
    const expression = String(node.attrs?.expression ?? '')
        .replace(/[{}]/g, '')
        .trim()
    if (!expression) {
        return ''
    }
    const fallback = node.attrs?.fallback
    if (typeof fallback === 'string' && fallback !== '') {
        return `{${expression} ?? '${fallback.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}'}`
    }
    return `{${expression}}`
}

export function withHogVariables(doc: JSONContent): JSONContent {
    if (doc.type === 'variable') {
        return { type: 'text', text: hogVariable(doc), ...(doc.marks ? { marks: doc.marks } : {}) }
    }
    if (!doc.content) {
        return doc
    }
    const content = doc.content.map(withHogVariables).filter((node) => node.type !== 'text' || node.text !== '')
    return { ...doc, content }
}

// Html blocks keep their markup as written, so a url can sit in double quotes, single quotes or no quotes at all.
const URL_ATTRIBUTE = /\b(href|src|background)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/gi
// Hog reads `\{` as a brace, not the start of a variable.
const HOG_EXPRESSION = /((?<!\\)\{[^{}]*\})/
// The whitespace a browser strips from the start of a url, written out or as a character reference.
const LEADING_WHITESPACE = /^(?:\s|&#0*(?:9|10|12|13|32);|&#x0*(?:9|a|c|d|20);|&(?:Tab|NewLine);)+/i
const CHECKED_URL = "{extractRegex(trim(f'"
// A value that ends the attribute, or starts a tag, could add its own attributes to the link or image.
const ATTRIBUTE_SAFE_REST = '[^\\x22\\x3c\\x3e]*'

/**
 * A url with a variable in it takes whatever the variable holds, so the send checks the filled-in url the way the
 * editor checks a typed one, and leaves the attribute empty when it isn't safe.
 */
export function withCheckedHogUrls(html: string): string {
    return html.replace(
        URL_ATTRIBUTE,
        (match, name: string, doubleQuoted?: string, singleQuoted?: string, unquoted?: string) => {
            const url = (doubleQuoted ?? singleQuoted ?? unquoted ?? '').replace(LEADING_WHITESPACE, '').trim()
            if (!url.includes('{') || url.startsWith(CHECKED_URL)) {
                return match
            }
            const attribute = name.toLowerCase()
            // The check is written in double quotes, which a double quote inside the url would end early.
            if (url.includes('"')) {
                return `${attribute}=""`
            }
            const template = url
                .split(HOG_EXPRESSION)
                .map((part, index) => (index % 2 === 1 ? part : part.replace(/\\(?!\{)/g, '\\\\').replace(/'/g, "\\'")))
                .join('')
            const start = attribute === 'href' ? '(?i:https?:|mailto:|tel:)|#|/' : '(?i:https?:)|/'
            // The url is filled in once and sent only if it matches, so the value checked is the value sent. The pattern
            // has no < or >, which a later save would escape and so break.
            return `${attribute}="${CHECKED_URL}${template}'), '^((?:${start})${ATTRIBUTE_SAFE_REST})$')}"`
        }
    )
}
