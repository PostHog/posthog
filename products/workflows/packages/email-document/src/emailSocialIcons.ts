import type { JSONContent } from './emailDocument'

export interface EmailSocialNetwork {
    key: string
    /** The old editor's name for it, which it also shows as the alt text. */
    label: string
    placeholder: string
}

export const EMAIL_SOCIAL_NETWORKS: EmailSocialNetwork[] = [
    { key: 'facebook', label: 'Facebook', placeholder: 'https://facebook.com/' },
    { key: 'instagram', label: 'Instagram', placeholder: 'https://instagram.com/' },
    { key: 'linkedin', label: 'LinkedIn', placeholder: 'https://linkedin.com/company/' },
    { key: 'x', label: 'X', placeholder: 'https://x.com/' },
    { key: 'twitter', label: 'Twitter', placeholder: 'https://twitter.com/' },
    { key: 'youtube', label: 'YouTube', placeholder: 'https://youtube.com/@' },
    { key: 'tiktok', label: 'TikTok', placeholder: 'https://tiktok.com/@' },
    { key: 'discord', label: 'Discord', placeholder: 'https://discord.gg/' },
    { key: 'github', label: 'GitHub', placeholder: 'https://github.com/' },
    { key: 'reddit', label: 'Reddit', placeholder: 'https://reddit.com/r/' },
    { key: 'whatsapp', label: 'WhatsApp', placeholder: 'https://wa.me/' },
    { key: 'pinterest', label: 'Pinterest', placeholder: 'https://pinterest.com/' },
    { key: 'medium', label: 'Medium', placeholder: 'https://medium.com/@' },
    { key: 'spotify', label: 'Spotify', placeholder: 'https://open.spotify.com/' },
    { key: 'slack', label: 'Slack', placeholder: 'https://join.slack.com/' },
    { key: 'dribbble', label: 'Dribbble', placeholder: 'https://dribbble.com/' },
    { key: 'behance', label: 'Behance', placeholder: 'https://behance.net/' },
    { key: 'email', label: 'Email', placeholder: 'hello@example.com' },
]

// pinned: the folder names under frontend/public/email/social, and the old editor's own names for these styles
export const EMAIL_SOCIAL_STYLES = [
    { key: 'circle', label: 'Circle' },
    { key: 'circle-black', label: 'Circle, black' },
    { key: 'circle-white', label: 'Circle, white' },
    { key: 'rounded', label: 'Rounded' },
    { key: 'rounded-black', label: 'Rounded, black' },
    { key: 'squared', label: 'Square' },
    { key: 'squared-black', label: 'Square, black' },
] as const

export type EmailSocialStyle = (typeof EMAIL_SOCIAL_STYLES)[number]['key']

export interface EmailSocialIcon {
    network: string
    url: string
}

export interface EmailSocialAttrs {
    icons: EmailSocialIcon[]
    iconStyle: EmailSocialStyle
    iconSize: number
    spacing: number
}

export const DEFAULT_SOCIAL_ICON_SIZE = 32
export const DEFAULT_SOCIAL_SPACING = 8

const NETWORKS_BY_KEY = new Map(EMAIL_SOCIAL_NETWORKS.map((network) => [network.key, network]))

export function socialNetwork(key: string): EmailSocialNetwork | undefined {
    return NETWORKS_BY_KEY.get(key)
}

/** The network the old editor calls `name`, matched the way its icon file names are. */
export function socialNetworkFromOldEditorName(name: unknown): EmailSocialNetwork | undefined {
    return NETWORKS_BY_KEY.get(
        String(name ?? '')
            .toLowerCase()
            .replace(/[^a-z0-9]/g, '')
    )
}

export function safeSocialStyle(value: unknown): EmailSocialStyle | undefined {
    return EMAIL_SOCIAL_STYLES.find((style) => style.key === value)?.key
}

// Like every other number setting, a saved size outside the field's limits keeps rendering as saved.
function savedNumber(value: unknown, fallback: number): number {
    const number = typeof value === 'number' ? value : parseFloat(String(value ?? ''))
    return Number.isFinite(number) && number >= 0 ? Math.round(number) : fallback
}

/** The block's settings with anything unknown dropped, so a document from the API can't render an icon we don't host. */
export function safeSocialAttrs(attrs: Record<string, any> | undefined): EmailSocialAttrs {
    const icons = Array.isArray(attrs?.icons) ? attrs.icons : []
    return {
        icons: icons
            .filter((icon: any) => icon && typeof icon === 'object' && NETWORKS_BY_KEY.has(icon.network))
            .map((icon: any) => ({ network: String(icon.network), url: String(icon.url ?? '') })),
        iconStyle: safeSocialStyle(attrs?.iconStyle) ?? 'circle',
        iconSize: savedNumber(attrs?.iconSize, DEFAULT_SOCIAL_ICON_SIZE),
        spacing: savedNumber(attrs?.spacing, DEFAULT_SOCIAL_SPACING),
    }
}

let iconOrigin: string | null = null

/** A server has no page to take the origin from, so it passes the instance's own address. */
export function setSocialIconOrigin(origin: string): void {
    iconOrigin = origin.replace(/\/+$/, '')
}

/**
 * Where an icon is served from. Emails are read away from PostHog, so the address is absolute, on the instance that
 * sent it, and the files never move: changing one changes every email already sent.
 */
export function socialIconUrl(network: string, style: EmailSocialStyle): string {
    const origin = iconOrigin ?? (typeof window !== 'undefined' ? window.location.origin : '')
    return `${origin}/static/email/social/${style}/${network}.png`
}

/** An email address becomes a mailto link, as the old editor did for its Email icon. */
export function socialIconHref(icon: EmailSocialIcon): string {
    const url = icon.url.trim()
    if (icon.network === 'email' && url && !/^mailto:/i.test(url)) {
        return `mailto:${url}`
    }
    return url
}

export const STARTER_SOCIAL_ICONS: JSONContent = {
    type: 'emailSocial',
    attrs: {
        icons: [
            { network: 'facebook', url: '' },
            { network: 'instagram', url: '' },
            { network: 'linkedin', url: '' },
            { network: 'x', url: '' },
        ],
        iconStyle: 'circle',
        iconSize: DEFAULT_SOCIAL_ICON_SIZE,
        spacing: DEFAULT_SOCIAL_SPACING,
        emailStyle: { textAlign: 'center' },
    },
}
