import { WEB_URL_MARKER } from './link-tags'
import { OpeningTag, asciiLowerCase, readOpeningTag } from './opening-tag'

export type HrefAnchor = {
    html: string
    /** Null for a link whose Liquid URL the send-time check removed. It still counts toward link positions. */
    href: string | null
}

const COMMENT_START = /<!--(?!\[if\b[^<>]*\]>)/iy
const COMMENT_END = /(?<=--)>|--!>/g
const TAG_NAME = /<(\/?)([A-Za-z][^\t\n\f\r />]*)/y
const JAVASCRIPT_SCHEME = /^javascript:/i
const RAW_TEXT_ELEMENTS = ['script', 'style', 'textarea', 'title', 'xmp', 'iframe', 'noembed', 'noframes']
const FOREIGN_ELEMENTS = ['svg', 'math']
// SVG and MathML elements whose child tags HTML parses as HTML again. The element itself stays SVG or MathML, so
// CDATA directly inside it is still CDATA.
const HTML_INTEGRATION_POINTS = ['foreignobject', 'desc', 'title', 'mi', 'mo', 'mn', 'ms', 'mtext', 'annotation-xml']
const VOID_ELEMENTS = [
    'area',
    'base',
    'br',
    'col',
    'embed',
    'hr',
    'img',
    'input',
    'link',
    'meta',
    'source',
    'track',
    'wbr',
]
const CDATA_START = /<!\[CDATA\[/y
const DECLARATION_START = /<(?:[!?]|\/(?![A-Za-z]))/y

const rawTextEndFinder = (html: string): ((name: string, from: number) => number) => {
    const unclosed = new Set<string>()
    return (name, from) => {
        const endTag = new RegExp(`</${name}[\\t\\n\\f\\r />]`, 'gi')
        endTag.lastIndex = from
        const end = unclosed.has(name) ? -1 : (endTag.exec(html)?.index ?? -1)
        if (end === -1) {
            unclosed.add(name)
        }
        return end
    }
}

const trackableHref = (tag: OpeningTag): string | null =>
    tag.attributes.findLast(({ name, value }) => name === 'href' && value !== null && !JAVASCRIPT_SCHEME.test(value))
        ?.value ?? null

export type ScannedTag = {
    name: string
    isEndTag: boolean
    /** Index of the tag's `<`. */
    position: number
    attributesStart: number
    tag: OpeningTag
    inForeignContent: boolean
}

/**
 * Yields each tag the way an HTML parser reads the email: it skips comments (but not Outlook's conditional ones),
 * declarations, CDATA in SVG and MathML, and the text of raw-text elements such as `<style>`. Attributes are read only
 * for the tags `collect` names, so a large body does not hold every attribute of every tag.
 */
export function* scanTags(html: string, collect: (name: string) => boolean): Generator<ScannedTag> {
    let commentsCanClose = true
    let quotesCanClose = true
    let cdataCanClose = true
    let declarationsCanClose = true
    // The open elements that decide how the next tag is read. An SVG or MathML element is `foreign`, an integration
    // point is `integration`, and an HTML element opened inside one is `html`. Outside SVG and MathML nothing is kept.
    const open: { name: string; kind: 'foreign' | 'integration' | 'html' }[] = []
    const openCount = new Map<string, number>()
    const push = (name: string, kind: 'foreign' | 'integration' | 'html'): void => {
        open.push({ name, kind })
        openCount.set(name, (openCount.get(name) ?? 0) + 1)
    }
    const closeTo = (name: string): void => {
        if (!openCount.get(name)) {
            return
        }
        let entry = open.pop()
        while (entry) {
            openCount.set(entry.name, openCount.get(entry.name)! - 1)
            if (entry.name === name) {
                return
            }
            entry = open.pop()
        }
    }
    const current = (): 'foreign' | 'integration' | 'html' | undefined => open[open.length - 1]?.kind
    const rawTextEnd = rawTextEndFinder(html)

    for (let position = html.indexOf('<'); position !== -1; position = html.indexOf('<', position)) {
        COMMENT_START.lastIndex = position
        if (COMMENT_START.test(html)) {
            COMMENT_END.lastIndex = position + '<!--'.length
            commentsCanClose = commentsCanClose && COMMENT_END.test(html)
            position = commentsCanClose ? COMMENT_END.lastIndex : position + 1
            continue
        }
        CDATA_START.lastIndex = position
        if (current() !== undefined && current() !== 'html' && CDATA_START.test(html)) {
            const end: number = cdataCanClose ? html.indexOf(']]>', CDATA_START.lastIndex) : -1
            cdataCanClose = end !== -1
            position = cdataCanClose ? end + ']]>'.length : position + 1
            continue
        }
        DECLARATION_START.lastIndex = position
        if (DECLARATION_START.test(html)) {
            const end: number = declarationsCanClose ? html.indexOf('>', position) : -1
            declarationsCanClose = end !== -1
            position = declarationsCanClose ? end + 1 : position + 1
            continue
        }
        TAG_NAME.lastIndex = position
        const tagName = TAG_NAME.exec(html)
        if (!tagName) {
            position += 1
            continue
        }
        const name = asciiLowerCase(tagName[2])
        const isEndTag = tagName[1] === '/'
        const collectAttributes = collect(name)
        const attributesStart = TAG_NAME.lastIndex
        let tag = quotesCanClose ? readOpeningTag(html, attributesStart, collectAttributes) : null
        if (!tag || tag.end === -1) {
            quotesCanClose = false
            const cut = html.indexOf('>', attributesStart)
            if (cut === -1) {
                break
            }
            const { attributes, selfClosing } = readOpeningTag(
                html.slice(position, cut + 1),
                attributesStart - position,
                collectAttributes
            )
            tag = {
                selfClosing,
                attributes: attributes
                    .filter(({ end }) => end <= cut - position)
                    .map((attribute) => ({
                        ...attribute,
                        start: attribute.start + position,
                        end: attribute.end + position,
                    })),
                end: cut,
            }
        }
        const inForeignContent = current() === 'foreign'
        if (isEndTag) {
            closeTo(name)
        } else if (FOREIGN_ELEMENTS.includes(name)) {
            if (!tag.selfClosing) {
                push(name, 'foreign')
            }
        } else if (inForeignContent) {
            if (!tag.selfClosing && HTML_INTEGRATION_POINTS.includes(name)) {
                push(name, 'integration')
            }
        } else if (open.length > 0 && !VOID_ELEMENTS.includes(name)) {
            push(name, 'html')
        }
        yield { name, isEndTag, position, attributesStart, tag, inForeignContent }
        if (!isEndTag && !inForeignContent && RAW_TEXT_ELEMENTS.includes(name)) {
            const end = rawTextEnd(name, tag.end + 1)
            position = end === -1 ? tag.end + 1 : end
            continue
        }
        position = tag.end + 1
    }
}

export const replaceHrefAnchors = (html: string, replace: (anchor: HrefAnchor) => string): string => {
    const pieces: string[] = []
    let copiedUpTo = 0
    let open: { start: number; href: string | null } | null = null

    for (const { name, isEndTag, position, tag, inForeignContent } of scanTags(html, (name) => name === 'a')) {
        if (name !== 'a' || (inForeignContent && tag.selfClosing)) {
            continue
        }
        if (open) {
            const end = isEndTag ? tag.end + 1 : position
            pieces.push(
                html.slice(copiedUpTo, open.start),
                replace({ html: html.slice(open.start, end), href: open.href })
            )
            copiedUpTo = end
            open = null
        }
        if (!isEndTag) {
            const href = trackableHref(tag)
            const removed = href === null && tag.attributes.some(({ name }) => name === WEB_URL_MARKER)
            open = href === null && !removed ? null : { start: position, href }
        }
    }
    if (open) {
        pieces.push(html.slice(copiedUpTo, open.start), replace({ html: html.slice(open.start), href: open.href }))
        copiedUpTo = html.length
    }
    pieces.push(html.slice(copiedUpTo))
    return pieces.join('')
}
