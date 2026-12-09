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

const RAW_TEXT_ELEMENTS = /^(?:style|script|title|textarea)$/i
const CONDITIONAL_COMMENT = /<!--\[if\b[^<>]*\]>/iy
const COMMENT_END = /--!?>/g
const FOREIGN_CONTENT = /<(?:svg|math)[\s/>]/i
const UNESCAPED_VARIABLE = /(?<!\\)\{[^{}]*\}/g

function withoutVariables(text: string): string {
    let previous: string
    do {
        previous = text
        text = text.replace(UNESCAPED_VARIABLE, '')
    } while (text !== previous)
    return text
}

/** Reads one start tag from `<` and rewrites the attributes that hold a variable, keeping everything else as written. */
function checkedTag(html: string, from: number, limit: number): { text: string; end: number; tagName: string } {
    let text = ''
    let i = from + 1
    while (i < limit && !/[\s/>]/.test(html[i])) {
        i++
    }
    // A variable in a tag or attribute name would write the tag itself, so it's left out.
    const tagName = html.slice(from + 1, i).replace(VARIABLE, '')
    text += `<${tagName}`
    const tagKey = tagName.toLowerCase()
    while (i < limit) {
        const spaceStart = i
        while (i < limit && /[\s/]/.test(html[i])) {
            i++
        }
        text += html.slice(spaceStart, i)
        if (i >= limit || html[i] === '>') {
            break
        }
        const attributeStart = i
        while (i < limit && !/[\s/>=]/.test(html[i])) {
            i++
        }
        const name = html.slice(attributeStart, i)
        const nameHasVariable = name.includes('{')
        let j = i
        while (j < limit && /\s/.test(html[j])) {
            j++
        }
        if (j >= limit || html[j] !== '=') {
            text += nameHasVariable ? '' : name
            continue
        }
        j++
        while (j < limit && /\s/.test(html[j])) {
            j++
        }
        let value: string
        if (j < limit && (html[j] === '"' || html[j] === "'")) {
            const close = html.indexOf(html[j], j + 1)
            const valueEnd = close === -1 || close >= limit ? limit : close
            value = html.slice(j + 1, valueEnd)
            j = Math.min(limit, valueEnd + 1)
        } else {
            const valueStart = j
            while (j < limit && !/[\s>]/.test(html[j])) {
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
    if (i < limit && html[i] === '>') {
        text += '>'
        i++
    }
    return { text, end: i, tagName }
}

/**
 * A variable's value is written into the email as it is, so an attribute that holds one could end early or, for a url,
 * point anywhere. The send checks each such value once it's filled in, and leaves the attribute empty when it isn't
 * safe. Text between tags is left alone, and a comment keeps no variable, since a value could end the comment.
 */
export function withCheckedHogUrls(html: string): string {
    // In svg or math a style or title element holds markup, not text, so where it ends depends on where the svg ends.
    const foreign = FOREIGN_CONTENT.test(html)
    // Where each conditional comment or text-only element being read ends.
    const limits = [html.length]
    let textEnds: number[] = []
    // The searches below only move forward, so each one's last answer is kept and reused while it is still ahead.
    let commentEnd = { from: Infinity, close: -1, end: -1 }
    const endTags = new Map<string, { from: number; at: number }>()
    let out = ''
    let i = 0
    while (i < html.length) {
        const limit = limits[limits.length - 1]
        if (i >= limit) {
            limits.pop()
            continue
        }
        const open = html.indexOf('<', i)
        if (open === -1 || open >= limit) {
            out += html.slice(i, limit)
            i = limit
            continue
        }
        out += html.slice(i, open)
        const before = out.length
        const findCommentEnd = (from: number): { close: number; end: number } => {
            if (!(commentEnd.from <= from && commentEnd.close >= from)) {
                COMMENT_END.lastIndex = from
                const found = COMMENT_END.exec(html)
                commentEnd = found
                    ? { from, close: found.index, end: found.index + found[0].length }
                    : { from, close: html.length, end: html.length }
            }
            return commentEnd.end > limit ? { close: limit, end: limit } : commentEnd
        }
        CONDITIONAL_COMMENT.lastIndex = open
        const conditional = CONDITIONAL_COMMENT.exec(html)
        let end: number
        if (conditional && open + conditional[0].length <= limit) {
            // Email apps read the markup inside a conditional comment, so its variables need the same checks. Other apps
            // end the comment at its first `-->`, so the markup inside is read up to there and no further.
            end = open + conditional[0].length
            out += withoutVariables(conditional[0])
            limits.push(findCommentEnd(end).close)
        } else if (html.startsWith('<!--', open)) {
            end = findCommentEnd(open + 2).end
            out += withoutVariables(html.slice(open, end))
        } else if (open + 1 < limit && /[a-z]/i.test(html[open + 1])) {
            const tag = checkedTag(html, open, limit)
            out += tag.text
            end = tag.end
            if (RAW_TEXT_ELEMENTS.test(tag.tagName)) {
                const key = tag.tagName.toLowerCase()
                let endTag = endTags.get(key)
                if (!endTag || endTag.from > end || endTag.at < end) {
                    const pattern = new RegExp(`</${key}(?=[\\s/>])`, 'gi')
                    pattern.lastIndex = end
                    endTag = { from: end, at: pattern.exec(html)?.index ?? html.length }
                    endTags.set(key, endTag)
                }
                const textEnd = Math.min(endTag.at, limit)
                // Its contents are still read as markup, in case an email app reads them that way, but a tag in them
                // can't run past the end tag, where a browser ends the text.
                if (foreign) {
                    if (textEnds[textEnds.length - 1] !== textEnd) {
                        textEnds.push(textEnd)
                    }
                } else {
                    limits.push(textEnd)
                }
            }
        } else {
            out += '<'
            end = open + 1
        }
        if (textEnds.length && textEnds[0] <= open) {
            textEnds = textEnds.filter((textEnd) => textEnd > open)
        }
        // Read as markup, this piece runs past where it would end as text, so the two readings disagree on everything
        // after it. Nothing from here on keeps a variable.
        if (textEnds.some((textEnd) => textEnd > open && textEnd < end)) {
            return out.slice(0, before) + withoutVariables(html.slice(open))
        }
        i = end
    }
    return out
}
