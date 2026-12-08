import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

import { addTrackingToEmail, decodeHtmlEntitiesInHref } from '../email-tracking.service'
import { scanTags } from './href-anchors'
import { BLOCKED_LINK_MARKER } from './link-tags'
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

const SCRIPT_SCHEMES = ['javascript:', 'vbscript:', 'data:']

// Only these tags open a link when clicked: anchors, image map areas, and Outlook's VML shapes such as its buttons.
const canLink = (name: string): boolean => name === 'a' || name === 'area' || name.startsWith('v:')

// Reads the scheme the way a browser does: it trims control characters and spaces, and drops tabs and newlines.
const hasScriptScheme = (href: string): boolean => {
    const url = decodeHtmlEntitiesInHref(href).replace(/[\t\n\r]/g, '')
    let start = 0
    while (start < url.length && url.charCodeAt(start) <= 0x20) {
        start++
    }
    const scheme = url.slice(start, start + 'javascript:'.length).toLowerCase()
    return SCRIPT_SCHEMES.some((blocked) => scheme.startsWith(blocked))
}

/**
 * A Liquid link takes its scheme from the recipient's data, which the editor can't check when the email is saved.
 * This replaces any link that would run script or open a `data:` page, and leaves web, `mailto:`, `tel:` and app
 * links as written.
 */
export const removeScriptLinks = (html: string): string => {
    const nextHref = /href/gi
    let hrefAt = nextHref.exec(html)?.index ?? -1
    if (hrefAt === -1) {
        return html
    }
    let output = ''
    let cursor = 0
    // Attributes are read only for a tag whose text holds `href`, so a long email allocates nothing per tag.
    for (const { name, isEndTag, position, attributesStart, tag } of scanTags(html, () => false)) {
        if (hrefAt < position) {
            nextHref.lastIndex = position
            hrefAt = nextHref.exec(html)?.index ?? -1
            if (hrefAt === -1) {
                break
            }
        }
        if (isEndTag || hrefAt > tag.end || !canLink(name)) {
            continue
        }
        const { attributes } = readOpeningTagOrCut(html.slice(position, tag.end + 1), attributesStart - position)
        for (const { name, value, start, end } of attributes) {
            if (name === 'href' && value !== null && hasScriptScheme(value)) {
                output += html.slice(cursor, position + start) + BLOCKED_LINK_MARKER
                cursor = position + end
            }
        }
    }
    return output + html.slice(cursor)
}

export const tagEmailLinks = (unchecked: string, utm: UtmTagging | null, runTag: WorkflowRunTag | null): string => {
    const html = removeScriptLinks(unchecked)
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
