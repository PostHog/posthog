// The policy is the boundary, together with a sandbox that allows nothing. Remote images, stylesheets and fonts stay
// blocked, so opening a preview can't tell a remote host who looked or whose values the email holds.
const BLOCKED_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
// Only after a person asks, and only images: remote stylesheets and fonts stay blocked.
const IMAGES_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data: https:; font-src data:; base-uri 'none'; form-action 'none'"

// No policy directive covers these. A refresh navigates the frame, which a sandbox without allow-scripts already
// refuses, a connection hint can open a connection to its host, and the email's own referrer policy would replace
// ours. Removing them backs up the sandbox; the policy above stays the boundary for everything else, so a tag that
// survives this removal still loads nothing.
const OUTSIDE_THE_POLICY =
    'meta[http-equiv="refresh" i], meta[name="referrer" i], link[rel~="preconnect" i], link[rel~="dns-prefetch" i], link[rel~="prefetch" i], link[rel~="prerender" i]'

// A doctype at the very start decides the rendering mode, so the policy goes right after it. Only the whitespace the
// HTML tokenizer skips counts: anything else before the doctype starts the body, and a policy there would be ignored.
const LEADING_DOCTYPE = /^[\t\n\f\r ]*<!doctype[^>]*>/i

function doctypeOf(doc: Document): string {
    const { doctype } = doc
    if (!doctype) {
        return ''
    }
    const publicId = doctype.publicId ? ` PUBLIC "${doctype.publicId}"` : ''
    const systemId = doctype.systemId ? `${doctype.publicId ? '' : ' SYSTEM'} "${doctype.systemId}"` : ''
    return `<!DOCTYPE ${doctype.name}${publicId}${systemId}>`
}

function removeOutsideThePolicy(root: ParentNode): void {
    root.querySelectorAll(OUTSIDE_THE_POLICY).forEach((element) => element.remove())
    // A link's own target outranks the base target, and a sandbox without allow-popups refuses only a new tab.
    root.querySelectorAll('a, area').forEach((link) => link.setAttribute('target', '_blank'))
    // A template's content, a declarative shadow root included, is a separate fragment that the query above skips.
    root.querySelectorAll('template').forEach((template) => removeOutsideThePolicy(template.content))
}

// Serializing can turn text into markup: text inside an svg `style` is written out raw, so the frame parses a tag
// there that the removal above never saw. Cleaning until the output stops changing removes such a tag too. An email
// that still changes after these passes is built to evade them, so its preview stays empty.
const MAX_CLEANING_PASSES = 4

function cleanedEmail(html: string): string {
    let current = html
    for (let pass = 0; pass < MAX_CLEANING_PASSES; pass++) {
        const doc = new DOMParser().parseFromString(current, 'text/html')
        removeOutsideThePolicy(doc)
        const next = doctypeOf(doc) + doc.documentElement.outerHTML
        if (next === current) {
            return next
        }
        current = next
    }
    return ''
}

/**
 * Builds the document a sandboxed email preview frame renders, with remote resources blocked until `loadRemote`.
 *
 * The policy is written as the first tag of the final document rather than placed inside the parsed email. The
 * frame's own parser reads it before any of the email's markup, so it lands in the head however that markup is
 * written or re-parsed. A later policy in the email can only narrow it, because every policy in a document applies.
 * The base target opens links in a new tab, which a sandbox without allow-popups refuses, so a click can't navigate
 * the preview.
 */
export function emailPreviewDocument(html: string, { loadRemote }: { loadRemote: boolean }): string {
    const email = cleanedEmail(html)

    const policy = loadRemote ? IMAGES_POLICY : BLOCKED_POLICY
    const head = `<meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="referrer" content="no-referrer"><base target="_blank">`
    const doctype = LEADING_DOCTYPE.exec(email)?.[0] ?? ''
    return doctype + head + email.slice(doctype.length)
}
