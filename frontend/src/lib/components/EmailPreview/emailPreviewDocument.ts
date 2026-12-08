// The policy is the boundary, together with a sandbox that allows nothing. Images load the way a mail client loads
// them. Remote stylesheets, fonts, frames and forms stay blocked.
const PREVIEW_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data: https:; font-src data:; base-uri 'none'; form-action 'none'"

// No policy directive covers these. A refresh navigates the frame, which a sandbox without allow-scripts already
// refuses, a connection hint can open a connection to its host, and the email's own referrer policy would replace
// ours. Removing them backs up the sandbox; the policy above stays the boundary for everything else, so a tag that
// survives this removal still loads nothing.
const OUTSIDE_THE_POLICY =
    'meta[http-equiv="refresh" i], meta[name="referrer" i], link[rel~="preconnect" i], link[rel~="dns-prefetch" i], link[rel~="prefetch" i], link[rel~="prerender" i]'

// The dashboard's own parser reads every tag it is given, and some browser releases let a referrer policy in parsed
// markup reach the dashboard. So these tags leave the raw text before that parser sees it. Anything else in a meta or
// link tag that names one of these words goes too, which costs a preview nothing.
const RAW_META_OR_LINK = /<(?:meta|link)\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi
const NAMES_OUTSIDE_THE_POLICY = /referrer|refresh|preconnect|prefetch|prerender/i

function withoutRawTagsOutsideThePolicy(html: string): string {
    return html.replace(RAW_META_OR_LINK, (tag) => (NAMES_OUTSIDE_THE_POLICY.test(tag) ? '' : tag))
}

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
        const doc = new DOMParser().parseFromString(withoutRawTagsOutsideThePolicy(current), 'text/html')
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
 * Builds the document a sandboxed email preview frame renders.
 *
 * The policy is written as the first tag of the final document rather than placed inside the parsed email. The
 * frame's own parser reads it before any of the email's markup, so it lands in the head however that markup is
 * written or re-parsed. A later policy in the email can only narrow it, because every policy in a document applies.
 * The base target opens links in a new tab, which a sandbox without allow-popups refuses, so a click can't navigate
 * the preview.
 */
export function emailPreviewDocument(html: string): string {
    const email = cleanedEmail(html)

    const head = `<meta http-equiv="Content-Security-Policy" content="${PREVIEW_POLICY}"><meta name="referrer" content="no-referrer"><base target="_blank">`
    const doctype = LEADING_DOCTYPE.exec(email)?.[0] ?? ''
    return doctype + head + email.slice(doctype.length)
}
