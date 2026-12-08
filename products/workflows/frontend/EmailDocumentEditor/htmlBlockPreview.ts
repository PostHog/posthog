const ABSOLUTE_HTTPS_URL = /https:\/\/[^\s"'`()<>\\,]+/gi
// Google Fonts stylesheets load their font files from this host, which the html itself never names.
const GOOGLE_FONT_FILES = 'https://fonts.gstatic.com'

/** The last two labels of a host name, which is enough to tell PostHog's own hosts from an image host. */
function siteOf(hostname: string): string {
    return hostname.split('.').slice(-2).join('.')
}

/**
 * Where the preview can load images, media, styles and fonts from: data urls, the app's own uploaded images, and the
 * https hosts the html names. A request to any other PostHog host would carry the viewer's session, so those hosts
 * are left out.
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
        if (url.hostname !== appSite && !url.hostname.endsWith(`.${appSite}`)) {
            origins.add(url.origin)
        }
    }
    return ['data:', `${appOrigin}/uploaded_media/`, ...origins].join(' ')
}

/**
 * The html block's html as its preview shows it, with a policy that runs no script, loads no frame, and requests
 * nothing from PostHog except uploaded images. The html sent in the email is not changed.
 */
export function htmlBlockPreviewDocument(html: string, appOrigin: string): string {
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
    // A frame's srcdoc is a whole document, and a meta refresh navigates the frame, which the policy can't stop.
    // Neither attribute name can be written as a character reference, so renaming every match turns all of them off.
    let preview = html.replace(/srcdoc/gi, 'data-srcdoc')
    if (/http-equiv/i.test(preview)) {
        preview = preview.replace(/<meta(?=[\s/>])/gi, '<x-meta')
    }
    // Before any doctype, which an iframe's srcdoc ignores anyway, so that the policy comes before everything it covers.
    return `<meta http-equiv="Content-Security-Policy" content="${policy}">${preview}`
}
