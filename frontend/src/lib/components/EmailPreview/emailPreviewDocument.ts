// The policy is the boundary, together with a sandbox that allows nothing. Remote images, stylesheets and fonts stay
// blocked, so opening a preview can't tell a remote host who looked or whose values the email holds.
const BLOCKED_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
// Only after a person asks, and only images: remote stylesheets and fonts stay blocked.
const IMAGES_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data: https:; font-src data:; base-uri 'none'; form-action 'none'"

// A doctype at the very start decides the rendering mode, so the policy goes right after it. Only the whitespace the
// HTML tokenizer skips counts: anything else before the doctype starts the body, and a policy there would be ignored.
const LEADING_DOCTYPE = /^[\t\n\f\r ]*<!doctype[^>]*>/i

/**
 * Builds the document a sandboxed email preview frame renders, with remote resources blocked until `loadRemote`.
 *
 * The policy is written as the first tag of the document rather than placed by parsing the email. The frame's own
 * parser reads it before any of the email's markup, so it lands in the head however that markup is written. A later
 * policy in the email can only narrow it, because every policy in a document applies. The base target opens links in
 * a new tab, which a sandbox without allow-popups refuses, so a click can't navigate the preview.
 */
export function emailPreviewDocument(html: string, { loadRemote }: { loadRemote: boolean }): string {
    const policy = loadRemote ? IMAGES_POLICY : BLOCKED_POLICY
    const head = `<meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="referrer" content="no-referrer"><base target="_blank">`
    const doctype = LEADING_DOCTYPE.exec(html)?.[0] ?? ''
    return doctype + head + html.slice(doctype.length)
}
