import type { JSONContent } from '@tiptap/core'

export interface EmailVideoAttrs {
    url: string
    /** Empty means the provider's own preview image, when it has one at a fixed address. */
    thumbnail: string
    /** Draws a play button over the thumbnail. Off for a thumbnail that already has one, as the old editor's do. */
    playButton: boolean
    alt: string
}

export type EmailVideoProvider = 'youtube' | 'vimeo'

export interface EmailVideoSource {
    provider: EmailVideoProvider
    id: string
}

export const VIDEO_PLAY_BUTTON_SIZE = 64

const YOUTUBE_ID = /^[\w-]{11}$/

export function videoSource(url: string): EmailVideoSource | null {
    let parsed: URL
    try {
        parsed = new URL(url.trim())
    } catch {
        return null
    }
    const host = parsed.hostname.replace(/^(www\.|m\.)/, '')
    const path = parsed.pathname.split('/').filter(Boolean)
    if (host === 'youtu.be' && YOUTUBE_ID.test(path[0] ?? '')) {
        return { provider: 'youtube', id: path[0] }
    }
    if (host === 'youtube.com' || host === 'youtube-nocookie.com') {
        const id = parsed.searchParams.get('v') ?? (['shorts', 'embed', 'live'].includes(path[0]) ? path[1] : null)
        return id && YOUTUBE_ID.test(id) ? { provider: 'youtube', id } : null
    }
    if (host === 'vimeo.com' || host === 'player.vimeo.com') {
        const id = path.find((part) => /^\d+$/.test(part))
        return id ? { provider: 'vimeo', id } : null
    }
    return null
}

/**
 * YouTube serves every video's preview at a fixed address. Vimeo only hands its out through an API call, so a Vimeo
 * video needs a thumbnail picked by hand.
 */
export function providerThumbnail(url: string): string {
    const source = videoSource(url)
    return source?.provider === 'youtube' ? `https://i.ytimg.com/vi/${source.id}/hqdefault.jpg` : ''
}

export function videoThumbnail(attrs: EmailVideoAttrs): string {
    return attrs.thumbnail.trim() || providerThumbnail(attrs.url)
}

/** A thumbnail the provider serves, which never has a play button of its own. */
export function isProviderThumbnail(url: string): boolean {
    try {
        const host = new URL(url).hostname
        return host === 'i.ytimg.com' || host === 'img.youtube.com' || host.endsWith('.vimeocdn.com')
    } catch {
        return false
    }
}

export function safeVideoAttrs(attrs: Record<string, any> | undefined): EmailVideoAttrs {
    return {
        url: String(attrs?.url ?? ''),
        thumbnail: String(attrs?.thumbnail ?? ''),
        playButton: attrs?.playButton !== false,
        alt: String(attrs?.alt ?? ''),
    }
}

/**
 * Served by the instance that sent the email, as the email's other hosted images are. Emails already sent link to it,
 * so the file never moves.
 */
export function playButtonUrl(): string {
    const origin = typeof window !== 'undefined' ? window.location.origin : ''
    return `${origin}/static/email/video/play.png`
}

export const STARTER_VIDEO: JSONContent = {
    type: 'emailVideo',
    attrs: { url: '', thumbnail: '', playButton: true, alt: '', emailStyle: { textAlign: 'center' } },
}
