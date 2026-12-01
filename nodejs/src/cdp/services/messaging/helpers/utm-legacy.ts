import { decodeHtmlEntitiesInHref } from '../email-tracking.service'
import { escapeHtml } from './escape-html'
import type { UtmTags } from './utm'

const ATTRIBUTE_REGEX = /\s([^\s"'<>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g

const hostOf = (url: string): string | null => {
    try {
        return new URL(url).host
    } catch {
        return null
    }
}

const addUtmTagsToUrl = (url: string, tags: UtmTags, siteHost: string | null): string | null => {
    if (url.includes('{{') || url.includes('{%')) {
        return null
    }
    let parsed: URL
    try {
        parsed = new URL(url)
    } catch {
        return null
    }
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.host === siteHost) {
        return null
    }
    const missing = Object.entries(tags).filter(([key, value]) => value && !parsed.searchParams.has(key))
    if (missing.length === 0) {
        return null
    }
    const hashIndex = url.indexOf('#')
    const base = hashIndex === -1 ? url : url.slice(0, hashIndex)
    const hash = hashIndex === -1 ? '' : url.slice(hashIndex)
    const separator = !base.includes('?') ? '?' : base.endsWith('?') || base.endsWith('&') ? '' : '&'
    const query = missing.map(([key, value]) => `${key}=${encodeURIComponent(value)}`).join('&')
    return `${base}${separator}${query}${hash}`
}

const findTagEnd = (html: string, from: number): number => {
    let quote: string | null = null
    for (let i = from; i < html.length; i++) {
        const char = html[i]
        if (quote) {
            if (char === quote) {
                quote = null
            }
        } else if (char === '"' || char === "'") {
            quote = char
        } else if (char === '>') {
            return i
        }
    }
    return -1
}

const tagAnchor = (anchor: string, tags: UtmTags, siteHost: string | null): string => {
    const attributes = [...anchor.matchAll(ATTRIBUTE_REGEX)]
    if (attributes.some((attribute) => attribute[1].toLowerCase() === 'data-ph-no-utm')) {
        return anchor
    }
    const href = attributes.find((attribute) => attribute[1].toLowerCase() === 'href')
    const value = href ? (href[2] ?? href[3]) : undefined
    if (!href || value === undefined) {
        return anchor
    }
    const tagged = addUtmTagsToUrl(decodeHtmlEntitiesInHref(value), tags, siteHost)
    if (tagged === null) {
        return anchor
    }
    const quote = href[2] !== undefined ? '"' : "'"
    const encoded = escapeHtml(tagged)
    const start = href.index! + href[0].indexOf('=')
    return anchor.slice(0, start) + `=${quote}${encoded}${quote}` + anchor.slice(href.index! + href[0].length)
}

export const addUtmTagsToEmailLegacy = (html: string, tags: UtmTags, siteUrl: string): string => {
    const siteHost = hostOf(siteUrl)
    const lower = html.toLowerCase()
    let output = ''
    let cursor = 0
    while (cursor < html.length) {
        const start = lower.indexOf('<a', cursor)
        if (start === -1) {
            break
        }
        const after = lower[start + 2]
        if (after !== undefined && !/[\s>/]/.test(after)) {
            output += html.slice(cursor, start + 2)
            cursor = start + 2
            continue
        }
        const end = findTagEnd(html, start + 2)
        if (end === -1) {
            break
        }
        output += html.slice(cursor, start) + tagAnchor(html.slice(start, end + 1), tags, siteHost)
        cursor = end + 1
    }
    return output + html.slice(cursor)
}
