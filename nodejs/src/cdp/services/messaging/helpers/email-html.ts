import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

import { addTrackingToEmail, decodeHtmlEntitiesInHref } from '../email-tracking.service'
import { scanTags } from './href-anchors'
import { WEB_URL_MARKER } from './link-tags'
import { readOpeningTagOrCut } from './opening-tag'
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
// The tags the email editor marks: the video's links, its thumbnail image, the cell behind the play button, and
// Outlook's drawing of the thumbnail.
const MARKED_TAGS = new Set(['a', 'img', 'td', 'v:fill'])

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
    let nextMarker = html.indexOf(WEB_URL_MARKER)
    if (nextMarker === -1) {
        return html
    }
    let output = ''
    let cursor = 0
    // Attributes are read only for a tag whose text holds the marker, so a long email allocates nothing per tag.
    for (const { name, isEndTag, position, attributesStart, tag } of scanTags(html, () => false)) {
        if (nextMarker < position) {
            nextMarker = html.indexOf(WEB_URL_MARKER, position)
            if (nextMarker === -1) {
                break
            }
        }
        if (isEndTag || nextMarker > tag.end || !MARKED_TAGS.has(name)) {
            continue
        }
        const { attributes } = readOpeningTagOrCut(html.slice(position, tag.end + 1), attributesStart - position)
        if (!attributes.some(({ name }) => name === WEB_URL_MARKER)) {
            continue
        }
        for (const { name, value, start, end } of attributes) {
            if (URL_ATTRIBUTES.has(name) && !isWebUrl(value ?? '')) {
                output += html.slice(cursor, position + start)
                cursor = position + end
            }
        }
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
