import { getDomain } from 'tldts'

import { HogFunctionInvocationGlobalsWithInputs } from '~/cdp/types'
import { throwIfDeadlinePassed } from '~/cdp/utils/deadline'
import { LiquidRenderBudget, LiquidRenderer } from '~/cdp/utils/liquid'

import { decodeHtmlEntitiesInHref } from '../email-tracking.service'
import { escapeHtml } from './escape-html'
import { WORKFLOW_RUN_PARAM, isNeverClickTracked, removeWorkflowRunTag } from './link-tags'
import { addUtmTagsToEmailLegacy } from './utm-legacy'

export type UtmTags = {
    utm_source: string
    utm_medium: string
    utm_campaign: string
    utm_content: string
}

type LinkTags = Record<string, string>

export type WorkflowRunTag = {
    runId: string | null
    senderEmail: string
    siteUrl: string
}

const UTM_KEYS = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content'] as const

export const UTM_VALUE_LIMIT_CHARS = 1_000

export const utmValueOverLimit = (raw: unknown): (typeof UTM_KEYS)[number] | undefined =>
    raw && typeof raw === 'object'
        ? UTM_KEYS.find((key) => {
              const value = (raw as Record<string, unknown>)[key]
              return typeof value === 'string' && value.length > UTM_VALUE_LIMIT_CHARS
          })
        : undefined

const ATTRIBUTE_REGEX =
    /[\t\n\f\r ]([^\t\n\f\r "'<>/=]+)(?:[\t\n\f\r ]*=[\t\n\f\r ]*(?:"([^"]*)"|'([^']*)'|([^\t\n\f\r >]+)))?/g

type Attribute = RegExpMatchArray

type Anchor = {
    html: string
    attributes: Attribute[]
}

type LinkTagger = {
    isOptedOut: (anchor: Anchor) => boolean
    tagUrl: (url: string) => string | null
}

const attributesOf = (anchor: string): Attribute[] => [...anchor.matchAll(ATTRIBUTE_REGEX)]

const attributeName = (attribute: Attribute): string => attribute[1].toLowerCase()

const attributeValue = (attribute: Attribute): string | undefined => attribute[2] ?? attribute[3] ?? attribute[4]

const isOptedOutOfUtmTags = ({ attributes }: Anchor): boolean =>
    attributes.some((attribute) => attributeName(attribute) === 'data-ph-no-utm')

export const renderUtmOverrides = (
    raw: unknown,
    globals: HogFunctionInvocationGlobalsWithInputs,
    onError: (key: string, message: string) => void,
    deadline?: AbortSignal
): Record<string, string> => {
    const rendered: Record<string, string> = {}
    if (!raw || typeof raw !== 'object') {
        return rendered
    }
    for (const key of UTM_KEYS) {
        const value = (raw as Record<string, unknown>)[key]
        if (typeof value !== 'string' || !value.trim()) {
            continue
        }
        throwIfDeadlinePassed(deadline)
        try {
            rendered[key] = decodeHtmlEntitiesInHref(
                LiquidRenderer.renderWithHogFunctionGlobals(value, globals, new LiquidRenderBudget(deadline))
            )
        } catch (error) {
            onError(key, error instanceof Error ? error.message : String(error))
        }
    }
    return rendered
}

export const resolveUtmTags = (defaults: UtmTags, rendered: unknown): UtmTags => {
    const custom = rendered && typeof rendered === 'object' ? (rendered as Record<string, unknown>) : {}
    const tags = { ...defaults }
    for (const key of UTM_KEYS) {
        const value = custom[key]
        if (typeof value === 'string' && value.trim()) {
            tags[key] = value.trim()
        }
    }
    return tags
}

const hostOf = (url: string): string | null => {
    try {
        return new URL(url).host
    } catch {
        return null
    }
}

const isStrippedByUrlParser = (char: string): boolean => char <= ' '

const trimUrlWhitespace = (href: string): string => {
    let start = 0
    let end = href.length
    while (start < end && isStrippedByUrlParser(href[start])) {
        start++
    }
    while (end > start && isStrippedByUrlParser(href[end - 1])) {
        end--
    }
    return href.slice(start, end)
}

const parseTaggableUrl = (url: string, isTaggedHost: (url: URL) => boolean): URL | null => {
    if (url.includes('{{') || url.includes('{%')) {
        return null
    }
    let parsed: URL
    try {
        parsed = new URL(url)
    } catch {
        return null
    }
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || !isTaggedHost(parsed)) {
        return null
    }
    return parsed
}

const addTagsToUrl = (url: string, tags: LinkTags, isTaggedHost: (url: URL) => boolean): string | null => {
    const parsed = parseTaggableUrl(url, isTaggedHost)
    if (!parsed) {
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

const tagAnchor = (anchor: string, tagger: LinkTagger): string => {
    const attributes = attributesOf(anchor)
    if (tagger.isOptedOut({ html: anchor, attributes })) {
        return anchor
    }
    const href = attributes.find((attribute) => attributeName(attribute) === 'href')
    const value = href ? attributeValue(href) : undefined
    if (!href || value === undefined) {
        return anchor
    }
    const tagged = tagger.tagUrl(trimUrlWhitespace(decodeHtmlEntitiesInHref(value)))
    if (tagged === null) {
        return anchor
    }
    const quote = href[3] !== undefined ? "'" : '"'
    const encoded = escapeHtml(tagged)
    const start = href.index! + href[0].indexOf('=')
    return anchor.slice(0, start) + `=${quote}${encoded}${quote}` + anchor.slice(href.index! + href[0].length)
}

const findAnchorStart = (html: string, from: number): number => {
    const anchorStart = /<a/gi
    anchorStart.lastIndex = from
    return anchorStart.exec(html)?.index ?? -1
}

const addTagsToEmailLinks = (html: string, tagger: LinkTagger): string => {
    let output = ''
    let cursor = 0
    while (cursor < html.length) {
        const start = findAnchorStart(html, cursor)
        if (start === -1) {
            break
        }
        const after = html[start + 2]
        if (after !== undefined && !/[\s>/]/.test(after)) {
            output += html.slice(cursor, start + 2)
            cursor = start + 2
            continue
        }
        const end = findTagEnd(html, start + 2)
        if (end === -1) {
            break
        }
        output += html.slice(cursor, start) + tagAnchor(html.slice(start, end + 1), tagger)
        cursor = end + 1
    }
    return output + html.slice(cursor)
}

const registrableDomainOf = (hostname: string): string | null => getDomain(hostname, { allowPrivateDomains: true })

export const addUtmTagsToEmail = (html: string, tags: UtmTags, siteUrl: string, fixedScanner: boolean): string => {
    if (!fixedScanner) {
        return addUtmTagsToEmailLegacy(html, tags, siteUrl)
    }
    const siteHost = hostOf(siteUrl)
    return addTagsToEmailLinks(html, {
        isOptedOut: isOptedOutOfUtmTags,
        tagUrl: (url) => addTagsToUrl(url, tags, (parsed) => parsed.host !== siteHost),
    })
}

const SIGNATURE_PARAMS = new Set(['signature', 'sig', 'x-amz-signature', 'x-goog-signature', 'hmac', '_hash'])

const isSigned = (parsed: URL): boolean =>
    [...parsed.searchParams.keys()].some((key) => SIGNATURE_PARAMS.has(key.toLowerCase()))

export const addWorkflowRunTagToEmail = (html: string, { runId, senderEmail, siteUrl }: WorkflowRunTag): string => {
    const senderDomain = registrableDomainOf(senderEmail.slice(senderEmail.lastIndexOf('@') + 1))
    if (!senderDomain) {
        return html
    }
    const siteHost = hostOf(siteUrl)
    const isTaggable = (parsed: URL): boolean =>
        parsed.host !== siteHost && registrableDomainOf(parsed.hostname) === senderDomain && !isSigned(parsed)
    return addTagsToEmailLinks(html, {
        isOptedOut: (anchor) => isNeverClickTracked(anchor.html) || isOptedOutOfUtmTags(anchor),
        tagUrl: (url) => {
            if (runId !== null) {
                return addTagsToUrl(removeWorkflowRunTag(url), { [WORKFLOW_RUN_PARAM]: runId }, isTaggable)
            }
            const stripped = removeWorkflowRunTag(url)
            return stripped !== url && parseTaggableUrl(stripped, isTaggable) ? stripped : null
        },
    })
}
