import { CyclotronJobInvocationHogFunction } from '~/cdp/types'
import { isDevEnv, isTestEnv } from '~/common/utils/env-utils'

import { isClickTrackingEnabled } from '../../hogflows/hogflow-sensitivity'
import { replaceHrefAnchors } from './href-anchors'
import { hasClickTrackingOptOut, hasSesNoTrack } from './link-tags'
import { Attribute, readOpeningTagOrCut } from './opening-tag'
import { SES_LINK_INDEX_TAG } from './ses'
import { EmailTrackingCodeSigner } from './tracking-code'

/**
 * How anchors in the email body are prepared for click attribution.
 *
 * `redirect` rewrites each href to our own `/public/m/redirect` endpoint, which records the click
 * before forwarding. Used on the maildev path, where no provider webhook exists.
 *
 * `ses` leaves hrefs pointing at their real destination and instead annotates each anchor with the
 * attributes SES reads when it rewrites links for its own click tracking. SES is the sole click
 * source on this path, so wrapping the href as well would only bury the destination inside a
 * per-send URL that the Click event then reports verbatim. SES also adds its own open pixel, and
 * the pixel handler records nothing in production, so this mode adds no pixel of ours.
 */
export type EmailTrackingMode = 'redirect' | 'ses'

const addAttributeToOpeningTag = (openingTag: string, attribute: string): string => {
    if (!openingTag.endsWith('>')) {
        return openingTag
    }
    const attributes = openingTag.slice(0, -1)
    const withoutSelfClose = /[\t\n\f\r "']\/$/.test(attributes) ? attributes.slice(0, -1) : attributes
    return `${withoutSelfClose.trimEnd()} ${attribute}>`
}

const replaceAttribute = (html: string, attribute: Attribute, replacement: string): string =>
    html.slice(0, attribute.start) + replacement + html.slice(attribute.end)

const withSesLinkIndexTag = (openingTag: string, attributes: Attribute[], linkIndex: number): string => {
    const tag = `${SES_LINK_INDEX_TAG}:${linkIndex}`
    const existing = attributes.find(({ name }) => name === 'ses:tags')
    if (!existing) {
        return addAttributeToOpeningTag(openingTag, `ses:tags="${tag}"`)
    }
    // An HTML parser keeps only the first of two same-named attributes, so emitting a second
    // `ses:tags` would silently discard whichever set loses. Merge into the author's existing
    // value instead so both their tags and ours reach SES. SES separates pairs with `;` and
    // allows only `0-9 A-Z a-z - _` in a value, so any other separator makes one malformed tag.
    const value = (existing.value ?? '').replaceAll('"', '&quot;')
    return replaceAttribute(openingTag, existing, `ses:tags="${value ? `${value};` : ''}${tag}"`)
}

/**
 * Resolve the identifier to attribute engagement events to. `event.distinct_id` is the canonical
 * source for both flows: event-triggered runs carry it from the trigger event, and batch/scheduled
 * runs have it backfilled by the cyclotron worker from the person's resolved distinct_id (see the
 * `getCyclotronPerson` backfill in cdp-cyclotron-worker-hogflow.consumer.ts). We deliberately do
 * NOT derive it from `globals.person` — `person.id` is the person UUID, which was never ingested as
 * a distinct_id and would mint a phantom person, and `person.distinct_id` is the same source already
 * folded into `event.distinct_id` upstream. If there's no distinct_id we skip capture rather than
 * emit an unattributable event.
 */
export const resolveEmailEngagementDistinctId = (
    invocation: Pick<CyclotronJobInvocationHogFunction, 'state'>
): string | undefined => {
    return invocation.state?.globals?.event?.distinct_id || undefined
}

export const resolveEmailTrackingDistinctId = (
    invocation: Pick<CyclotronJobInvocationHogFunction, 'state' | 'hogFunction'>
): string | undefined => {
    return invocation.state?.send?.tracking.captureEngagement === false
        ? undefined
        : resolveEmailEngagementDistinctId(invocation)
}

// HTML attribute values arrive entity-encoded (e.g. `&amp;`, `&#38;`). Decode before
// percent-encoding for the tracking redirect, otherwise `?a=1&amp;b=2` round-trips
// through `target=` as a literal `&amp;` and breaks the destination page's query string.
const HTML_ENTITY_REGEX = /&(?:(amp|lt|gt|quot|apos|AMP|LT|GT|QUOT)|#(\d+)|#[xX]([0-9a-fA-F]+));/g
const NAMED_ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }

export const decodeHtmlEntitiesInHref = (value: string): string => {
    return value.replace(HTML_ENTITY_REGEX, (_match, named, dec, hex) => {
        if (named) {
            return NAMED_ENTITIES[named.toLowerCase()]
        }
        const code = dec ? parseInt(dec, 10) : parseInt(hex, 16)
        // `String.fromCodePoint` throws RangeError above 0x10FFFF — `Number.isFinite` alone
        // wouldn't catch e.g. `&#x200000;` since `parseInt` happily returns a finite value.
        if (code < 0 || code > 0x10ffff) {
            return _match
        }
        // HTML decodes a surrogate to U+FFFD. A lone one makes `encodeURIComponent` throw and fails the send.
        return code >= 0xd800 && code <= 0xdfff ? '\uFFFD' : String.fromCodePoint(code)
    })
}

// A browser drops tabs and newlines anywhere in a URL, and control characters before it, then reads the scheme.
const isJavascriptHref = (href: string): boolean => {
    const url = href.replace(/[\t\n\r]/g, '')
    let start = 0
    while (start < url.length && (url.charCodeAt(start) <= 0x20 || /\s/.test(url[start]))) {
        start++
    }
    return url.slice(start, start + 'javascript:'.length).toLowerCase() === 'javascript:'
}

export const addTrackingToEmail = (
    html: string,
    invocation: CyclotronJobInvocationHogFunction,
    signer: EmailTrackingCodeSigner,
    isTest = false,
    mode: EmailTrackingMode = 'redirect'
): string => {
    // Only carry distinct_id in the in-email pixel/redirect URLs in dev/test, where those handlers
    // record metrics. In production they don't (SES webhooks own open/click attribution via the
    // signed header), so embedding distinct_id in the public `ph_id` would be unused — and worse,
    // a tracked-link click could leak the recipient identifier to the destination via the Referer.
    const distinctId = isDevEnv() || isTestEnv() ? resolveEmailTrackingDistinctId(invocation) : undefined
    // The pixel and redirect codes carry the sending version too. SES-attributed opens and clicks
    // read the version off the signed header instead, but a provider we track ourselves has these
    // URLs as its only carrier, and without the version its engagement cannot split by version.
    const trackingInvocation = { ...invocation, distinctId, workflowVersion: invocation.state.renderedWorkflowVersion }

    // Incremented for every anchor with an href, including ones that turn out to be opted
    // out or unsafe, so the index stays tied to document position instead of shifting with how
    // many anchors happened to be trackable. The same template therefore yields the same indices
    // on every send, which is what makes counts comparable across recipients.
    let anchorIndex = 0
    const allLinksOptedOut = !isClickTrackingEnabled(invocation)
    const redirectUrls = new Map<string, string>()

    html = replaceHrefAnchors(html, ({ html: m, href: rawHref }) => {
        const linkIndex = anchorIndex++
        if (rawHref === null) {
            return m
        }
        const href = decodeHtmlEntitiesInHref(rawHref)
        // The anchor scan skips literal `javascript:` hrefs, but an attacker could entity-encode
        // the scheme (e.g. `java&#x73;cript:`) to slip past it; re-check after decoding.
        if (isJavascriptHref(href)) {
            return m
        }
        // Per-link opt-out. Leaves the href on its own domain so mobile universal links /
        // app deeplinks resolve - routing through our cross-domain redirect breaks them.
        // Match only the opening <a> tag so a marker in the link's inner HTML (a child
        // element's attribute or literal link text) can't silently disable tracking.
        const { attributes, end } = readOpeningTagOrCut(m, '<a'.length)
        const openingTag = m.slice(0, end + 1)
        const optedOut = allLinksOptedOut || hasClickTrackingOptOut(openingTag)

        if (mode === 'ses') {
            // SES rewrites every http(s) anchor once click tracking is on, and it honors only its
            // own `ses:no-track`. Translating the opt-out into that attribute is what actually
            // keeps a universal link or app deeplink off awstrack.me; leaving the href alone (the
            // `redirect` mode's opt-out) does nothing here.
            if (optedOut) {
                return hasSesNoTrack(openingTag)
                    ? m
                    : addAttributeToOpeningTag(openingTag, 'ses:no-track') + m.slice(openingTag.length)
            }
            return withSesLinkIndexTag(openingTag, attributes, linkIndex) + m.slice(openingTag.length)
        }

        if (optedOut) {
            return m
        }
        const tracked = redirectUrls.get(href) ?? signer.redirectUrl(trackingInvocation, href, isTest)
        redirectUrls.set(href, tracked)

        // replace just the href in the original tag to preserve other attributes
        const hrefAttribute = attributes.find(({ name, value }) => name === 'href' && value !== null)!
        return replaceAttribute(m, hrefAttribute, `href="${tracked}"`)
    })

    if (mode === 'ses') {
        return html
    }
    const pixelUrl = signer.pixelUrl(trackingInvocation, isTest)
    return html.replace('</body>', `<img src="${pixelUrl}" style="display: none;" /></body>`)
}
