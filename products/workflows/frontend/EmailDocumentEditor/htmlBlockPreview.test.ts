import { htmlBlockPreviewDocument, uploadedImageUrls } from './htmlBlockPreview'

describe('htmlBlockPreviewDocument', () => {
    const appOrigin = 'https://us.posthog.com'
    const preview = (html: string, uploadedImages?: Record<string, string>): Document =>
        new DOMParser().parseFromString(htmlBlockPreviewDocument(html, appOrigin, uploadedImages), 'text/html')
    const policy = (doc: Document): Record<string, string[]> =>
        Object.fromEntries(
            (doc.querySelector('meta[http-equiv="Content-Security-Policy"]')?.getAttribute('content') ?? '')
                .split(';')
                .map((directive) => directive.trim().split(/\s+/))
                .map(([name, ...sources]) => [name, sources])
        )

    it('loads images only from the hosts the html names outside PostHog, and shows uploaded images inline', () => {
        const html =
            '<!DOCTYPE html><html><head><style>body{background:url(https://cdn.example.com/bg.png)}</style></head>' +
            '<body><img src="/api/users/@me/"><img src="https://eu.posthog.com/api/users/@me/">' +
            '<img src="https://us.posthog.com./api/users/@me/">' +
            '<!-- https://%2a/ --><img src="https://us.posthog.com/uploaded_media/0a1b"><img src="/uploaded_media/2c3d">' +
            '<img src="https://images.example.org/uploaded_media/0a1b"><img src="https://us.posthog.com:99999/uploaded_media/4e5f">' +
            '</body></html>'
        const doc = preview(html, {
            'https://us.posthog.com/uploaded_media/0a1b': 'data:image/png;base64,AAAA',
            '/uploaded_media/2c3d': '',
        })

        expect(policy(doc)['img-src']).toEqual([
            'data:',
            'https://fonts.gstatic.com',
            'https://cdn.example.com',
            'https://images.example.org',
        ])
        expect(policy(doc)['frame-src']).toEqual(["'none'"])
        expect(policy(doc)['default-src']).toEqual(["'none'"])
        expect(doc.head.firstElementChild?.getAttribute('http-equiv')).toEqual('Content-Security-Policy')
        expect([...doc.querySelectorAll('img')].slice(-4, -1).map((img) => img.getAttribute('src'))).toEqual([
            'data:image/png;base64,AAAA',
            '/uploaded_media/2c3d',
            'https://images.example.org/uploaded_media/0a1b',
        ])
        expect(uploadedImageUrls(html, appOrigin)).toEqual([
            'https://us.posthog.com/uploaded_media/0a1b',
            '/uploaded_media/2c3d',
        ])
    })

    it('stops inlining a repeated uploaded image once the preview holds enough of them', () => {
        const image = `data:image/png;base64,${'A'.repeat(6 * 1024 * 1024)}`
        const document = htmlBlockPreviewDocument('<img src="/uploaded_media/0a1b">'.repeat(4), appOrigin, {
            '/uploaded_media/0a1b': image,
        })

        expect(document.split(image)).toHaveLength(4)
        expect(document.endsWith('<img src="/uploaded_media/0a1b">')).toBe(true)
    })

    it('turns off nested documents, meta refreshes and referrers', () => {
        const doc = preview(
            '<meta http-equiv="refresh" content="0;url=/logout"><meta name="&#114;eferrer" content="unsafe-url">' +
                '<iframe SRCDOC="&lt;img src=/api/users/@me/&gt;"></iframe>' +
                '<img src="https://images.example.org/a.png" referrerPolicy="unsafe-url"><p>Hi</p>'
        )

        expect([...doc.querySelectorAll('meta')].map((meta) => meta.getAttribute('content'))).toEqual([
            expect.stringContaining("default-src 'none'"),
            'no-referrer',
        ])
        expect(doc.querySelector('iframe')?.hasAttribute('srcdoc')).toBe(false)
        expect(doc.querySelector('img')?.hasAttribute('referrerpolicy')).toBe(false)
        expect(doc.body.textContent).toEqual('Hi')
    })
})
