import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

import { addTrackingToEmail, decodeHtmlEntitiesInHref } from '../email-tracking.service'
import { WEB_URL_MARKER } from './link-tags'
import { asciiLowerCase, readOpeningTag, readOpeningTagOrCut } from './opening-tag'
import { maybeAddPreheaderToEmail } from './preheader'
import { EmailTrackingCodeSigner } from './tracking-code'
import {
    UtmTags,
    WorkflowRunTag,
    addUtmTagsToEmail,
    addWorkflowRunTagToEmail,
    renderUtmOverrides,
    resolveUtmTags,
} from './utm'

export type UtmTagging = {
    tags: UtmTags
    siteUrl: string
    fixedScanner: boolean
}

export type SesTracking = {
    invocation: CyclotronJobInvocationHogFunction
    signer: EmailTrackingCodeSigner
    isTest: boolean
}

export const utmTagsFor = (
    invocation: CyclotronJobInvocationHogFunction,
    onRenderError: (key: string, message: string) => void,
    deadline?: AbortSignal
): UtmTags | null => {
    const metadata = invocation.hogFunction.metadata
    if (metadata?.utm_tags_enabled !== true) {
        return null
    }
    return resolveUtmTags(
        {
            utm_source: 'posthog',
            utm_medium: 'email',
            utm_campaign: metadata.hog_flow_name ?? invocation.hogFunction.name,
            utm_content: metadata.hog_flow_action_name ?? '',
        },
        renderUtmOverrides(metadata.utm_params, invocation.state.globals, onRenderError, deadline)
    )
}

const URL_ATTRIBUTES = new Set(['href', 'src', 'background'])
const RAW_TEXT_ELEMENTS = new Set(['script', 'style', 'textarea', 'title', 'xmp', 'iframe', 'noembed', 'noframes'])
// Outlook's conditional comments hold the video's VML, so only a plain comment is skipped.
const TAG_OR_COMMENT = /<!--(?!\[if\b[^<>]*\]>)|<([A-Za-z][^\t\n\f\r />]*)/g
// As in HTML, `<!-->` is a whole comment, which the editor's `<!--[if !mso]><!-->` relies on.
const COMMENT_END = /(?<=--)>|--!>/g

// Reads the scheme the way a browser does (it trims control characters and spaces, and drops tabs and newlines)
// without parsing the whole URL, because parsing a recipient's oversized hostname can stall the worker.
const isWebUrl = (value: string): boolean => {
    const url = decodeHtmlEntitiesInHref(value).replace(/[\t\n\r]/g, '')
    let start = 0
    while (start < url.length && url.charCodeAt(start) <= 0x20) {
        start++
    }
    return /^https?:/i.test(url.slice(start, start + 'https:'.length))
}

/** Removes each URL attribute of a marked tag that is not an http(s) link, so a link without one is plain content. */
export const removeNonWebUrls = (html: string): string => {
    if (!html.includes(WEB_URL_MARKER)) {
        return html
    }
    const unclosedRawText = new Set<string>()
    const rawTextEnd = (name: string, from: number): number => {
        const endTag = new RegExp(`</${name}[\\t\\n\\f\\r />]`, 'gi')
        endTag.lastIndex = from
        const end = unclosedRawText.has(name) ? -1 : (endTag.exec(html)?.index ?? -1)
        if (end === -1) {
            unclosedRawText.add(name)
        }
        return end
    }
    const tagStart = new RegExp(TAG_OR_COMMENT)
    let output = ''
    let cursor = 0
    // After one unclosed quote, every later tag is cut at its next `>`, so a broken email still costs linear time.
    let quotesCanClose = true
    for (let match = tagStart.exec(html); match; match = tagStart.exec(html)) {
        if (!match[1]) {
            const commentEnd = new RegExp(COMMENT_END)
            commentEnd.lastIndex = match.index + '<!--'.length
            if (!commentEnd.test(html)) {
                break
            }
            tagStart.lastIndex = commentEnd.lastIndex
            continue
        }
        const attributesStart = tagStart.lastIndex
        let tag = quotesCanClose ? readOpeningTag(html, attributesStart) : null
        let offset = 0
        if (!tag || tag.end === -1) {
            quotesCanClose = false
            const cut = html.indexOf('>', attributesStart)
            if (cut === -1) {
                break
            }
            tag = readOpeningTagOrCut(html.slice(match.index, cut + 1), attributesStart - match.index)
            offset = match.index
        }
        if (tag.attributes.some(({ name }) => name === WEB_URL_MARKER)) {
            for (const { name, value, start, end } of tag.attributes) {
                if (URL_ATTRIBUTES.has(name) && !isWebUrl(value ?? '')) {
                    output += html.slice(cursor, start + offset)
                    cursor = end + offset
                }
            }
        }
        const name = asciiLowerCase(match[1])
        const textEnd = RAW_TEXT_ELEMENTS.has(name) ? rawTextEnd(name, tag.end + offset + 1) : -1
        tagStart.lastIndex = textEnd === -1 ? tag.end + offset + 1 : textEnd
    }
    return output + html.slice(cursor)
}

export const tagEmailLinks = (unchecked: string, utm: UtmTagging | null, runTag: WorkflowRunTag | null): string => {
    const html = removeNonWebUrls(unchecked)
    const addUtm = (value: string): string =>
        utm ? addUtmTagsToEmail(value, utm.tags, utm.siteUrl, utm.fixedScanner) : value
    if (runTag?.queryFreeLinksOnly) {
        return addUtm(addWorkflowRunTagToEmail(html, runTag))
    }
    const utmTagged = addUtm(html)
    return runTag ? addWorkflowRunTagToEmail(utmTagged, runTag) : utmTagged
}

export const htmlForSes = (html: string, tracking: SesTracking | null, preheader?: string): string =>
    maybeAddPreheaderToEmail(
        tracking ? addTrackingToEmail(html, tracking.invocation, tracking.signer, tracking.isTest, 'ses') : html,
        preheader
    )
