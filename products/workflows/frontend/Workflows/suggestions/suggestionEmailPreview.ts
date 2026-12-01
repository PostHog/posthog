const BLOCKED_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; form-action 'none'"
const REMOTE_POLICY =
    "default-src 'none'; style-src 'unsafe-inline' https:; img-src data: https:; font-src data: https:; form-action 'none'"

function doctypeOf(doc: Document): string {
    const { doctype } = doc
    if (!doctype) {
        return ''
    }
    const publicId = doctype.publicId ? ` PUBLIC "${doctype.publicId}"` : ''
    const systemId = doctype.systemId ? `${doctype.publicId ? '' : ' SYSTEM'} "${doctype.systemId}"` : ''
    return `<!DOCTYPE ${doctype.name}${publicId}${systemId}>`
}

export function emailPreviewDocument(html: string, { loadRemote }: { loadRemote: boolean }): string {
    const doc = new DOMParser().parseFromString(html, 'text/html')
    doc.querySelectorAll('meta[http-equiv], base, iframe, frame, frameset, object, embed').forEach((element) =>
        element.remove()
    )

    const policy = doc.createElement('meta')
    policy.httpEquiv = 'Content-Security-Policy'
    policy.content = loadRemote ? REMOTE_POLICY : BLOCKED_POLICY
    const referrer = doc.createElement('meta')
    referrer.name = 'referrer'
    referrer.content = 'no-referrer'
    doc.head.prepend(policy, referrer)

    return doctypeOf(doc) + doc.documentElement.outerHTML
}
