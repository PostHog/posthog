import { htmlBlockPreviewDocument } from './htmlBlockPreview'

describe('htmlBlockPreviewDocument', () => {
    const preview = (html: string): Document =>
        new DOMParser().parseFromString(htmlBlockPreviewDocument(html, 'https://us.posthog.com'), 'text/html')
    const policy = (doc: Document): Record<string, string[]> =>
        Object.fromEntries(
            (doc.querySelector('meta[http-equiv="Content-Security-Policy"]')?.getAttribute('content') ?? '')
                .split(';')
                .map((directive) => directive.trim().split(/\s+/))
                .map(([name, ...sources]) => [name, sources])
        )

    it('loads images only from the hosts the html names outside PostHog, and uploaded images', () => {
        const doc = preview(
            '<!DOCTYPE html><html><head><style>body{background:url(https://cdn.example.com/bg.png)}</style></head>' +
                '<body><img src="/api/users/@me/"><img src="https://eu.posthog.com/api/users/@me/">' +
                '<img src="https://us.posthog.com/uploaded_media/1"><img src="https://images.example.org/a.png"></body></html>'
        )

        expect(policy(doc)['img-src']).toEqual([
            'data:',
            'https://us.posthog.com/uploaded_media/',
            'https://fonts.gstatic.com',
            'https://cdn.example.com',
            'https://images.example.org',
        ])
        expect(policy(doc)['frame-src']).toEqual(["'none'"])
        expect(policy(doc)['default-src']).toEqual(["'none'"])
        expect(doc.head.firstElementChild?.getAttribute('http-equiv')).toEqual('Content-Security-Policy')
        expect(doc.querySelectorAll('img')).toHaveLength(4)
    })

    it('turns off nested documents and meta refreshes', () => {
        const doc = preview(
            '<meta http-equiv="refresh" content="0;url=/logout"><meta name="color-scheme" content="light">' +
                '<iframe SRCDOC="&lt;img src=/api/users/@me/&gt;"></iframe><p>Hi</p>'
        )

        expect(doc.querySelectorAll('meta')).toHaveLength(1)
        expect(doc.querySelector('iframe')?.hasAttribute('srcdoc')).toBe(false)
        expect(doc.body.textContent).toEqual('Hi')
    })
})
