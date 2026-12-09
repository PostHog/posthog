import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

import { BLOCKED_URL_PREFIX } from './link-tags'
import { addTrackingToEmail } from './outbound-email-tracking'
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

// The attributes an email app could load or open a URL from. `href` also matches inside `xlink:href`.
const URL_ATTRIBUTE = /(?:xlink:)?href|src|background/gi
// How an HTML parser reads the start of an attribute's value once it has read the name.
const VALUE_START = /[\t\n\f\r ]*=[\t\n\f\r ]*(["']?)/y
const LONGEST_SCHEME = 'javascript:'.length

// Every entity that can spell out a scheme. Numeric ones decode without their `;` in an attribute too, and no named
// entity decodes to a plain ASCII letter, so the rest cannot change which scheme a browser reads.
const SCHEME_ENTITY = /&(?:#(\d+);?|#[xX]([\da-fA-F]+);?|(colon|Tab|NewLine|amp|AMP|lt|LT|gt|GT|quot|QUOT|apos);)/y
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

const decodeSchemeEntity = ([, decimal, hex, named]: RegExpExecArray): string => {
    if (named) {
        return NAMED_SCHEME_ENTITIES[named]
    }
    const code = decimal ? parseInt(decimal, 10) : parseInt(hex, 16)
    return code > 0 && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff) ? String.fromCodePoint(code) : '\uFFFD'
}

/**
 * Reads only as far into the value as its scheme, the way a browser does: it decodes entities, drops tabs and
 * newlines, and trims control characters and spaces from the start.
 */
const schemeAt = (html: string, start: number, quote: string): string => {
    let scheme = ''
    let i = start
    while (i < html.length && scheme.length < LONGEST_SCHEME) {
        const raw = html[i]
        if (quote ? raw === quote : /[\t\n\f\r >]/.test(raw)) {
            break
        }
        SCHEME_ENTITY.lastIndex = i
        const entity = raw === '&' ? SCHEME_ENTITY.exec(html) : null
        const char = entity ? decodeSchemeEntity(entity) : raw
        i = entity ? SCHEME_ENTITY.lastIndex : i + 1
        if (!/[\t\n\r]/.test(char) && (scheme !== '' || char.charCodeAt(0) > 0x20)) {
            scheme += char
        }
    }
    return scheme.toLowerCase()
}

/**
 * A Liquid URL takes its scheme from the recipient's data, which the editor can't check when the email is saved.
 * This turns off any URL attribute that would run script, and any link to a `data:` page, by renaming it. It checks
 * every place in the text that a parser could read as one, inside comments and style blocks too, so how the email
 * nests its tags can't hide one. A rename only adds text, so it can't change how the rest of the email reads. Web,
 * `mailto:`, `tel:` and app links, and `data:` images, stay as written.
 */
export const blockScriptUrls = (html: string): string => {
    let output = ''
    let cursor = 0
    URL_ATTRIBUTE.lastIndex = 0
    for (let match = URL_ATTRIBUTE.exec(html); match; match = URL_ATTRIBUTE.exec(html)) {
        VALUE_START.lastIndex = URL_ATTRIBUTE.lastIndex
        const value = VALUE_START.exec(html)
        if (!value) {
            continue
        }
        const scheme = schemeAt(html, VALUE_START.lastIndex, value[1])
        const blocked = /href$/i.test(match[0]) ? ['javascript:', 'vbscript:', 'data:'] : ['javascript:', 'vbscript:']
        if (blocked.some((prefix) => scheme.startsWith(prefix))) {
            output += html.slice(cursor, match.index) + BLOCKED_URL_PREFIX
            cursor = match.index
        }
    }
    return output + html.slice(cursor)
}

/** Every email goes through this before it is sent, which is also what keeps script links out of it. */
export const tagEmailLinks = (unchecked: string, utm: UtmTagging | null, runTag: WorkflowRunTag | null): string => {
    const html = blockScriptUrls(unchecked)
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
