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
        // A trailing dot names the same host, so `us.posthog.com.` still reaches PostHog.
        const hostname = url.hostname.replace(/\.+$/, '')
        if (hostname !== appSite && !hostname.endsWith(`.${appSite}`)) {
            origins.add(url.origin)
        }
    }
    return ['data:', `${appOrigin}/uploaded_media/`, ...origins].join(' ')
}

/**
 * The html block's html as its preview shows it, with a policy that runs no script, loads no frame, and requests
 * nothing from PostHog except uploaded images. Its requests send no referrer, because the measuring copy shares the
 * editor's url, which names the destination. The html sent in the email is not changed.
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
    // A frame's srcdoc is a whole document, a meta refresh navigates the frame, and a referrerpolicy attribute or a later
    // referrer meta would send the editor's url, none of which the policy can stop. An attribute or tag name can't be
    // written as a character reference, so renaming every match turns all of them off.
    const preview = html
        .replace(/srcdoc/gi, 'data-srcdoc')
        .replace(/referrerpolicy/gi, 'data-referrerpolicy')
        .replace(/<meta(?=[\s/>])/gi, '<x-meta')
    // Before any doctype, which an iframe's srcdoc ignores anyway, so that the policy comes before everything it covers.
    return `<meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="referrer" content="no-referrer">${preview}`
}
