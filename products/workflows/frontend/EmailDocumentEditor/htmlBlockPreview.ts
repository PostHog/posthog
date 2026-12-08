const ABSOLUTE_HTTPS_URL = /https:\/\/[^\s"'`()<>\\,]+/gi
const UPLOADED_IMAGE_URL = /(?:https?:\/\/[a-z0-9.:-]+|(?<=["'(=\s]))\/uploaded_media\/[0-9a-f-]+(?=["'\s)])/gi
// Uploaded images are small, and a larger file would only slow the editor down.
const MAX_UPLOADED_IMAGE_BYTES = 5 * 1024 * 1024
// Each place the html names an image gets its own copy, so repeating one url can't build a string too long to render.
const MAX_INLINED_IMAGE_BYTES = 20 * 1024 * 1024
// Google Fonts stylesheets load their font files from this host, which the html itself never names.
const GOOGLE_FONT_FILES = 'https://fonts.gstatic.com'

/** The last two labels of a host name, which is enough to tell PostHog's own hosts from an image host. */
function siteOf(hostname: string): string {
    return hostname.split('.').slice(-2).join('.')
}

/**
 * Where the preview can load images, media, styles and fonts from: data urls and the https hosts the html names. A
 * request to a PostHog host could carry the viewer's session, so those hosts are left out. CSP ignores a source's
 * path after a redirect, so no PostHog path can be let in either.
 */
function previewSources(html: string, appOrigin: string): string {
    const appSite = siteOf(new URL(appOrigin).hostname)
    const origins = new Set<string>([GOOGLE_FONT_FILES])
    for (const [match] of html.matchAll(ABSOLUTE_HTTPS_URL)) {
        let url: URL
        try {
            url = new URL(match)
        } catch {
            continue
        }
        // A trailing dot names the same host, so `us.posthog.com.` still reaches PostHog.
        const hostname = url.hostname.replace(/\.+$/, '')
        // Only a plain host name, since a value like `https://%2a` could otherwise reach the policy as a wildcard.
        if (
            /^[a-z0-9-]+(?:\.[a-z0-9-]+)*$/.test(hostname) &&
            hostname !== appSite &&
            !hostname.endsWith(`.${appSite}`)
        ) {
            origins.add(url.origin)
        }
    }
    return ['data:', ...origins].join(' ')
}

/** The app's own uploaded images the html shows, as written in it. */
export function uploadedImageUrls(html: string, appOrigin: string): string[] {
    const urls = [...html.matchAll(UPLOADED_IMAGE_URL)].map(([url]) => url)
    return [...new Set(urls)].filter(
        (url) => URL.canParse(url, appOrigin) && new URL(url, appOrigin).origin === appOrigin
    )
}

/**
 * An uploaded image as a data url, which the preview can show without requesting anything from PostHog. The image is
 * fetched without cookies, and nothing comes back when it isn't an image or the request is redirected.
 */
export async function uploadedImageDataUrl(url: string, appOrigin: string): Promise<string> {
    try {
        const response = await fetch(new URL(url, appOrigin), {
            credentials: 'omit',
            redirect: 'error',
            referrerPolicy: 'no-referrer',
        })
        const image = await response.blob()
        if (!response.ok || !/^image\/[a-z0-9.+-]+$/i.test(image.type) || image.size > MAX_UPLOADED_IMAGE_BYTES) {
            return ''
        }
        return await new Promise((resolve) => {
            const reader = new FileReader()
            reader.onload = () => resolve(String(reader.result))
            reader.onerror = () => resolve('')
            reader.readAsDataURL(image)
        })
    } catch {
        return ''
    }
}

/**
 * The html block's html as its preview shows it, with a policy that runs no script, loads no frame, and requests
 * nothing from PostHog. Uploaded images show from `uploadedImages`, keyed by their url as written. Its requests send no
 * referrer, because the measuring copy shares the editor's url, which names the destination. The html sent in the
 * email is not changed.
 */
export function htmlBlockPreviewDocument(
    html: string,
    appOrigin: string,
    uploadedImages: Record<string, string> = {}
): string {
    const sources = previewSources(html, appOrigin)
    const policy = [
        "default-src 'none'",
        `img-src ${sources}`,
        `media-src ${sources}`,
        `style-src 'unsafe-inline' ${sources}`,
        `font-src ${sources}`,
        "frame-src 'none'",
        "object-src 'none'",
        "form-action 'none'",
        "base-uri 'none'",
    ].join('; ')
    // A frame's srcdoc is a whole document, a meta refresh navigates the frame, and a referrerpolicy attribute or a later
    // referrer meta would send the editor's url, none of which the policy can stop. An attribute or tag name can't be
    // written as a character reference, so renaming every match turns all of them off.
    let inlinedBytes = 0
    const preview = html
        .replace(UPLOADED_IMAGE_URL, (url) => {
            const image = uploadedImages[url]
            if (!image || inlinedBytes + image.length > MAX_INLINED_IMAGE_BYTES) {
                return url
            }
            inlinedBytes += image.length
            return image
        })
        .replace(/srcdoc/gi, 'data-srcdoc')
        .replace(/referrerpolicy/gi, 'data-referrerpolicy')
        .replace(/<meta(?=[\s/>])/gi, '<x-meta')
    // Before any doctype, which an iframe's srcdoc ignores anyway, so that the policy comes before everything it covers.
    return `<meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="referrer" content="no-referrer">${preview}`
}
