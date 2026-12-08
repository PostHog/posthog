import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

import { addTrackingToEmail } from '../email-tracking.service'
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

const LINK_ATTRIBUTES = new Set(['href', 'xlink:href'])
// Every entity that can spell out a scheme. Numeric ones decode without their `;` in an attribute too, and no named
// entity decodes to a plain ASCII letter, so the rest cannot change which scheme a browser reads.
const SCHEME_ENTITY = /&(?:#(\d+);?|#[xX]([\da-fA-F]+);?|(colon|Tab|NewLine|amp|AMP|lt|LT|gt|GT|quot|QUOT|apos);)/g
const NAMED_SCHEME_ENTITIES: Record<string, string> = {
    colon: ':',
    Tab: '\t',
    NewLine: '\n',
    amp: '&',
    AMP: '&',
    lt: '<',
    LT: '<',
    gt: '>',
    GT: '>',
    quot: '"',
    QUOT: '"',
    apos: "'",
}

const decodeSchemeEntities = (href: string): string =>
    href.replace(SCHEME_ENTITY, (_entity, decimal, hex, named) => {
        if (named) {
            return NAMED_SCHEME_ENTITIES[named]
        }
        const code = decimal ? parseInt(decimal, 10) : parseInt(hex, 16)
        return code > 0 && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff) ? String.fromCodePoint(code) : '�'
    })

// Reads the scheme the way a browser does: it trims control characters and spaces, and drops tabs and newlines.
const hasScriptScheme = (href: string): boolean => {
    const url = decodeSchemeEntities(href).replace(/[\t\n\r]/g, '')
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
    // Attributes are read only for a tag whose text holds `href`. The rest are only scanned, which keeps the memory a
    // large email needs flat however many attributes its other tags carry.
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
        for (const attribute of attributes) {
            if (LINK_ATTRIBUTES.has(attribute.name) && attribute.value !== null && hasScriptScheme(attribute.value)) {
                const end = position + attribute.end
                // An attribute written straight after a quoted value, as in `href="javascript:x"title="t"`, would
                // otherwise run into the marker and become one unknown attribute.
                const separator = /[^\t\n\f\r />]/.test(html[end] ?? '') ? ' ' : ''
                output += html.slice(cursor, position + attribute.start) + BLOCKED_LINK_MARKER + separator
                cursor = end
            }
        }
    }
    return output + html.slice(cursor)
}

/** Every email goes through this before it is sent, which is also what keeps script links out of it. */
export const tagEmailLinks = (html: string, utm: UtmTagging | null, runTag: WorkflowRunTag | null): string => {
    const safeHtml = removeScriptLinks(html)
    const addUtm = (value: string): string =>
        utm ? addUtmTagsToEmail(value, utm.tags, utm.siteUrl, utm.fixedScanner) : value
    if (runTag?.queryFreeLinksOnly) {
        return addUtm(addWorkflowRunTagToEmail(safeHtml, runTag))
    }
    const utmTagged = addUtm(safeHtml)
    return runTag ? addWorkflowRunTagToEmail(utmTagged, runTag) : utmTagged
}

export const htmlForSes = (html: string, tracking: SesTracking | null, preheader?: string): string =>
    maybeAddPreheaderToEmail(
        tracking ? addTrackingToEmail(html, tracking.invocation, tracking.signer, tracking.isTest, 'ses') : html,
        preheader
    )
