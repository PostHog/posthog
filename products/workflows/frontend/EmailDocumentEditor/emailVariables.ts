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
        .trim()
        .replace(/^\{+|\}+$/g, '')
        .trim()
    // A brace inside the expression, such as a property named `{notes}`, would end the Hog expression early.
    if (!expression || /[{}]/.test(expression)) {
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

// Attributes a browser loads or follows. Links can also point at mail, a phone number or a part of the email.
const LINK_ATTRIBUTES = new Set(['href', 'xlink:href', 'action', 'formaction'])
const URL_ATTRIBUTES = new Set([
    ...LINK_ATTRIBUTES,
    'src',
    'srcset',
    'background',
    'poster',
    'data',
    'cite',
    'longdesc',
    'lowsrc',
    'dynsrc',
    'ping',
    'usemap',
    'codebase',
    'archive',
    'manifest',
    'icon',
    'profile',
])
// Hog reads `\{` as a brace, not the start of a variable.
const HOG_EXPRESSION = /((?<!\\)\{[^{}]*\})/
// The whitespace a browser strips from the start of a url, written out or as a character reference.
const LEADING_WHITESPACE = /^(?:\s|&#0*(?:9|10|12|13|32);|&#x0*(?:9|a|c|d|20);|&(?:Tab|NewLine);)+/i
const CHECKED_VALUE = '{extractRegex('
// A value that ends the attribute, or starts a tag, could add its own attributes or tags to the email.
const ATTRIBUTE_SAFE = '[^\\x22\\x3c\\x3e]*'
// In a style, parentheses and backslashes are how css loads a url or escapes its way to one.
const STYLE_SAFE = '[^\\x22\\x26\\x3c\\x3e\\x28\\x29\\x5c]*'
// A mailto link that came from a filled-in value can't carry `?` or `&`, which could add a hidden recipient.
const MAILTO_SAFE = '[^\\x22\\x26\\x3c\\x3e\\x3f]*'
const PLAIN_PATTERN = `^(${ATTRIBUTE_SAFE})$`
const STYLE_PATTERN = `^(${STYLE_SAFE})$`
const WRITTEN_MAILTO_PATTERN = `^((?i:mailto:)${ATTRIBUTE_SAFE})$`
const LINK_PATTERN = `^((?:(?i:https?:|tel:)|#|/)${ATTRIBUTE_SAFE}|(?i:mailto:)${MAILTO_SAFE})$`
const RESOURCE_PATTERN = `^((?:(?i:https?:)|/)${ATTRIBUTE_SAFE})$`
const VARIABLE = /\{[^{}]*\}/g

type ExpressionCheck = (expression: string, index: number) => string

function hogString(value: string, check?: ExpressionCheck): string {
    return value
        .split(HOG_EXPRESSION)
        .map((part, index) =>
            index % 2 === 1
                ? check
                    ? `{${check(part.slice(1, -1), index)}}`
                    : part
                : part.replace(/\\(?!\{)/g, '\\\\').replace(/'/g, "\\'")
        )
        .join('')
}

// A value in a style fills one property's value, like a color, size or font name, and can't start another declaration.
const STYLE_VALUE_PATTERN = '^([A-Za-z0-9#%.,\\x20-]*)$'
const styleValue: ExpressionCheck = (expression) =>
    `extractRegex(toString((${expression}) ?? ''), '${STYLE_VALUE_PATTERN}')`
const encodedValue: ExpressionCheck = (expression) => `encodeURLComponent(toString((${expression}) ?? ''))`
// Inside a written host a value can only add letters, digits and hyphens. At the end of the host it can only start the
// path, query or fragment, since anything else, like `-other.example` or `:x@other.example`, would change the host.
const HOST_LABEL_PATTERN = '^([A-Za-z0-9-]*)$'
const AFTER_HOST_PATTERN = `^((?:[/?#]${ATTRIBUTE_SAFE})?)$`

/** For a url whose host is written out with a variable in it, checks each of those values on its own. */
function hostChecks(value: string): ExpressionCheck | undefined {
    const parts = value.split(HOG_EXPRESSION)
    const scheme = parts[0].match(/^(?:https?:)?\/\//i)
    if (!scheme) {
        return undefined
    }
    const variables: number[] = []
    let hasWrittenHost = false
    let endsWithVariable = false
    for (let index = 0; index < parts.length; index++) {
        if (index % 2 === 1) {
            variables.push(index)
            endsWithVariable = true
            continue
        }
        const text = index === 0 ? parts[0].slice(scheme[0].length) : parts[index]
        const hostEnd = text.search(/[/?#\\]/)
        if ((hostEnd === -1 ? text : text.slice(0, hostEnd)) !== '') {
            hasWrittenHost = true
            endsWithVariable = false
        }
        if (hostEnd !== -1) {
            break
        }
    }
    // A host that is only a variable was chosen by whoever wrote the email.
    if (!hasWrittenHost || variables.length === 0) {
        return undefined
    }
    const last = variables[variables.length - 1]
    return (expression, index) => {
        if (!variables.includes(index)) {
            return expression
        }
        const pattern = endsWithVariable && index === last ? AFTER_HOST_PATTERN : HOST_LABEL_PATTERN
        return `extractRegex(toString((${expression}) ?? ''), '${pattern}')`
    }
}

/** Rewrites one attribute whose value has a variable in it, so the send checks the value once it's filled in. */
function checkedAttribute(tagName: string, name: string, value: string): string {
    const key = name.toLowerCase()
    // A meta tag's content can refresh the email to another page, which no filled-in value should decide.
    // srcdoc is parsed as a whole document, so a filled-in value could add its own tags.
    if ((tagName === 'meta' && key === 'content') || key === 'srcdoc') {
        return `${name}=""`
    }
    const isUrl = URL_ATTRIBUTES.has(key)
    const trimmed = isUrl ? value.replace(LEADING_WHITESPACE, '').trim() : value
    // The check is written in double quotes, which a double quote in the value would end early.
    if (trimmed.includes('"')) {
        return `${name}=""`
    }
    // In a mailto link a filled-in `&bcc=` would add a recipient, so each value is sent encoded.
    const writtenMailto = LINK_ATTRIBUTES.has(key) && /^mailto:/i.test(trimmed)
    const template = hogString(
        trimmed,
        writtenMailto ? encodedValue : isUrl ? hostChecks(trimmed) : key === 'style' ? styleValue : undefined
    )
    if (!isUrl) {
        return `${name}="${CHECKED_VALUE}f'${template}', '${key === 'style' ? STYLE_PATTERN : PLAIN_PATTERN}')}"`
    }
    const pattern = writtenMailto ? WRITTEN_MAILTO_PATTERN : LINK_ATTRIBUTES.has(key) ? LINK_PATTERN : RESOURCE_PATTERN
    // The value is filled in once and sent only if it matches, so the value checked is the value sent. The pattern has
    // no < or >, which a later save would escape and so break.
    return `${name}="${CHECKED_VALUE}trim(f'${template}'), '${pattern}')}"`
}

/**
 * The value as written before `checkedAttribute` wrapped it, when `value` is one of its checks, so an older check is
 * written again with the current ones instead of being kept as it is. Only this file's own patterns are unwrapped,
 * because an `extractRegex` written by hand can change the value it extracts.
 */
function writtenValue(value: string): string | undefined {
    const shapes = [
        ...[PLAIN_PATTERN, STYLE_PATTERN].map((pattern) => [`${CHECKED_VALUE}f'`, `', '${pattern}')}`]),
        ...[WRITTEN_MAILTO_PATTERN, LINK_PATTERN, RESOURCE_PATTERN].map((pattern) => [
            `${CHECKED_VALUE}trim(f'`,
            `'), '${pattern}')}`,
        ]),
    ]
    const shape = shapes.find(
        ([prefix, suffix]) =>
            value.length >= prefix.length + suffix.length && value.startsWith(prefix) && value.endsWith(suffix)
    )
    if (!shape) {
        return undefined
    }
    return value
        .slice(shape[0].length, value.length - shape[1].length)
        .split(HOG_EXPRESSION)
        .map((part, index) =>
            index % 2 === 1 ? `{${writtenExpression(part.slice(1, -1))}}` : part.replace(/\\([\\'])/g, '$1')
        )
        .join('')
}

function writtenExpression(expression: string): string {
    const wrappers = [
        ...[STYLE_VALUE_PATTERN, HOST_LABEL_PATTERN, AFTER_HOST_PATTERN].map((pattern) => [
            'extractRegex(toString((',
            `) ?? ''), '${pattern}')`,
        ]),
        ['encodeURLComponent(toString((', ") ?? ''))"],
    ]
    const wrapper = wrappers.find(
        ([prefix, suffix]) =>
            expression.length >= prefix.length + suffix.length &&
            expression.startsWith(prefix) &&
            expression.endsWith(suffix)
    )
    return wrapper ? expression.slice(wrapper[0].length, expression.length - wrapper[1].length) : expression
}

/** Reads one start tag from `<` and rewrites the attributes that hold a variable, keeping everything else as written. */
function checkedTag(html: string, from: number): { text: string; end: number } {
    let text = ''
    let i = from + 1
    while (i < html.length && !/[\s/>]/.test(html[i])) {
        i++
    }
    // A variable in a tag or attribute name would write the tag itself, so it's left out.
    const tagName = html.slice(from + 1, i).replace(VARIABLE, '')
    text += `<${tagName}`
    const tagKey = tagName.toLowerCase()
    while (i < html.length) {
        const spaceStart = i
        while (i < html.length && /[\s/]/.test(html[i])) {
            i++
        }
        text += html.slice(spaceStart, i)
        if (i >= html.length || html[i] === '>') {
            break
        }
        const attributeStart = i
        while (i < html.length && !/[\s/>=]/.test(html[i])) {
            i++
        }
        const name = html.slice(attributeStart, i)
        const nameHasVariable = name.includes('{')
        let j = i
        while (j < html.length && /\s/.test(html[j])) {
            j++
        }
        if (html[j] !== '=') {
            text += nameHasVariable ? '' : name
            continue
        }
        j++
        while (j < html.length && /\s/.test(html[j])) {
            j++
        }
        let value: string
        if (html[j] === '"' || html[j] === "'") {
            const close = html.indexOf(html[j], j + 1)
            const valueEnd = close === -1 ? html.length : close
            value = html.slice(j + 1, valueEnd)
            j = Math.min(html.length, valueEnd + 1)
        } else {
            const valueStart = j
            while (j < html.length && !/[\s>]/.test(html[j])) {
                j++
            }
            value = html.slice(valueStart, j)
        }
        const original = html.slice(attributeStart, j)
        // Event handlers run what they hold, and in a list like srcset or ping a filled-in value could add a url from
        // another host, so none of these takes a filled-in value.
        if (nameHasVariable || (value.includes('{') && /^(?:on|(?:image)?srcset$|ping$|archive$)/i.test(name))) {
            text += ''
        } else {
            text += value.includes('{') ? checkedAttribute(tagKey, name, writtenValue(value) ?? value) : original
        }
        i = j
    }
    if (html[i] === '>') {
        text += '>'
        i++
    }
    return { text, end: i }
}

// Outlook shows what `<!--[if mso]> … <![endif]-->` holds, so that part of the email is html like the rest of it.
const CONDITIONAL_COMMENT = /^(\[if[^\]]*\]>)([\s\S]*)(<!\[endif\])$/i
const CONDITIONAL_CODE_START = /<!--|<(style|script)(?=[\s/>]|$)/gi
const RAW_TEXT_ELEMENT = /^<(style|script|xmp|iframe|noembed|noframes|textarea|title)(?=[\s/>]|$)/i

/** Where the comment that starts at `open` ends, read the way a browser reads it: `<!-->` and `--!>` end one too. */
function commentEnd(html: string, open: number): { textEnd: number; end: number } {
    const dashes = html.indexOf('-->', open + 2)
    const bang = html.indexOf('--!>', open + 4)
    if (dashes === -1 && bang === -1) {
        return { textEnd: html.length, end: html.length }
    }
    if (bang !== -1 && (dashes === -1 || bang < dashes)) {
        return { textEnd: bang, end: bang + 4 }
    }
    return { textEnd: Math.max(dashes, open + 4), end: dashes + 3 }
}

/**
 * Applies `map` to the code in a comment's text, the part a Hog template must not read as variables: all of an ordinary
 * comment, but in a conditional comment only the style and script text, and everything after a comment opened inside it.
 */
export function mapCommentCode(comment: string, map: (code: string) => string): string {
    const conditional = comment.match(CONDITIONAL_COMMENT)
    if (!conditional) {
        return map(comment)
    }
    const [, start, html, end] = conditional
    let out = ''
    let from = 0
    while (from < html.length) {
        CONDITIONAL_CODE_START.lastIndex = from
        const code = CONDITIONAL_CODE_START.exec(html)
        const tagEnd = code?.[1] ? html.indexOf('>', code.index) : -1
        if (!code || tagEnd === -1) {
            out += code ? html.slice(from, code.index) + map(html.slice(code.index)) : html.slice(from)
            break
        }
        const close = new RegExp(`</${code[1]}(?=[\\s/>]|$)`, 'gi')
        close.lastIndex = tagEnd + 1
        const codeEnd = close.exec(html)?.index ?? html.length
        out += html.slice(from, tagEnd + 1) + map(html.slice(tagEnd + 1, codeEnd))
        from = codeEnd
    }
    return `${start}${out}${end}`
}

/**
 * A variable's value is written into the email as it is, so an attribute that holds one could end early or, for a url,
 * point anywhere. The send checks each such value once it's filled in, and leaves the attribute empty when it isn't
 * safe. Text between tags is left alone.
 */
export function withCheckedHogUrls(html: string): string {
    let out = ''
    let i = 0
    // A browser reads the content of a style, script or similar element as text, so a `<!--` in it starts no comment.
    // Tags in it are still checked, because inside svg or math the same elements hold markup.
    let rawTextEnd = 0
    while (i < html.length) {
        const open = html.indexOf('<', i)
        if (open === -1) {
            out += html.slice(i)
            break
        }
        out += html.slice(i, open)
        if (html.startsWith('<!--', open) && open >= rawTextEnd) {
            const { textEnd, end } = commentEnd(html, open)
            const conditional = html.slice(open + 4, textEnd).match(CONDITIONAL_COMMENT)
            out += conditional
                ? `<!--${conditional[1]}${withCheckedHogUrls(conditional[2])}${conditional[3]}${html.slice(textEnd, end)}`
                : html.slice(open, end)
            i = end
        } else if (/[a-z]/i.test(html[open + 1] ?? '')) {
            const tag = checkedTag(html, open)
            out += tag.text
            i = tag.end
            const rawText = html.slice(open, tag.end).match(RAW_TEXT_ELEMENT)
            if (rawText) {
                const close = new RegExp(`</${rawText[1]}(?=[\\s/>]|$)`, 'gi')
                close.lastIndex = i
                rawTextEnd = Math.max(rawTextEnd, close.exec(html)?.index ?? html.length)
            }
        } else {
            out += '<'
            i = open + 1
        }
    }
    return out
}
