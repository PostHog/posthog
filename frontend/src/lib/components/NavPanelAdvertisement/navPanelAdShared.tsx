import { useActions } from 'kea'

import type { AssetSvgProps } from '@posthog/brand'
import { IconX } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { navPanelAdvertisementLogic } from './NavPanelAdvertisementLogic'

/**
 * Which card filled the ad slot, sent as `card_type` on every ad-slot event.
 *
 * A broadcast is hand-authored in a feature flag and targeted by whoever wrote it. A product push
 * is chosen by the growth scheduler from an organization's `ProductPushCampaign` queue. Two cards
 * shared one event name once before, which made their impressions indistinguishable, so every
 * ad-slot event states its card outright.
 */
// pinned: analytics property values — renaming breaks dashboards
export const NAV_PANEL_CARD_TYPE = {
    BROADCAST: 'broadcast',
    MCP_CONNECT: 'mcp_connect',
    PRODUCT_PUSH: 'product_push',
} as const

/** Where an ad-slot card renders, sent as `placement` on its events. */
// pinned: analytics property values. Renaming them breaks dashboards.
export const NAV_PANEL_PLACEMENT = {
    SIDEBAR: 'sidebar',
    TODAY_HOME: 'today_home',
} as const

export type NavPanelPlacement = (typeof NAV_PANEL_PLACEMENT)[keyof typeof NAV_PANEL_PLACEMENT]

export const MAX_BROADCAST_CTAS = 2

export interface BroadcastCta {
    text: string
    /**
     * In-app path (`/insights`), absolute `https://` URL, or `mailto:` link. An absolute URL opens in a
     * new tab. Any other scheme fails validation, so a typo cannot turn into a `javascript:` link.
     */
    href: string
}

export interface BroadcastPayload {
    /** Slug identifying this broadcast, e.g. 'managed-warehouse-beta'. Keys dismissal state. */
    broadcast: string
    title: string
    /** Plain-text body. A payload needs `text`, `html`, or both. */
    text?: string
    /**
     * Rich body, shown instead of `text`. `BroadcastHtml` sanitizes it, so only basic formatting, lists,
     * and links survive.
     */
    html?: string
    /** Buttons under the body. The first one is the primary action. */
    ctas?: BroadcastCta[]
    /**
     * ProductKey the broadcast advertises, e.g. 'session_replay'. Optional, because a broadcast
     * need not be about a product at all (a legal notice, say). Set it whenever the broadcast does
     * promote one, so its impressions can be compared against the product push for that product.
     * When the product has an entry in `PRODUCT_PUSH_DISPLAY`, the cards also show its hog and color.
     */
    productKey?: string
}

export function broadcastDismissKey(broadcast: BroadcastPayload): string {
    // pinned: persisted dismissal key. Renaming it brings back every dismissed broadcast.
    return `broadcast-${broadcast.broadcast}`
}

const BROADCAST_CTA_HREF_PATTERN = /^(\/(?!\/)|https:\/\/|mailto:)/

function isNonEmptyString(value: unknown): value is string {
    return typeof value === 'string' && value.trim() !== ''
}

function isOptionalString(value: unknown): value is string | undefined {
    return value === undefined || typeof value === 'string'
}

function isBroadcastCta(value: unknown): value is BroadcastCta {
    const cta = value as BroadcastCta | null
    return (
        typeof cta === 'object' &&
        cta !== null &&
        isNonEmptyString(cta.text) &&
        isNonEmptyString(cta.href) &&
        BROADCAST_CTA_HREF_PATTERN.test(cta.href)
    )
}

/**
 * Payloads are hand-written JSON in a feature flag, so anything malformed hides the broadcast instead of
 * rendering half of it. Extra keys are ignored, which keeps payloads written for older versions of the
 * card (with `emoji` and `emojiLabel`) valid.
 */
export function isBroadcastPayload(value: unknown): value is BroadcastPayload {
    const payload = value as BroadcastPayload | null
    if (typeof payload !== 'object' || payload === null) {
        return false
    }

    const hasValidCtas =
        payload.ctas === undefined ||
        (Array.isArray(payload.ctas) && payload.ctas.length <= MAX_BROADCAST_CTAS && payload.ctas.every(isBroadcastCta))

    return (
        isNonEmptyString(payload.broadcast) &&
        isNonEmptyString(payload.title) &&
        isOptionalString(payload.text) &&
        isOptionalString(payload.html) &&
        (isNonEmptyString(payload.text) || isNonEmptyString(payload.html)) &&
        isOptionalString(payload.productKey) &&
        hasValidCtas
    )
}

/** Where the hog sits along the card's bottom edge, so each illustration can be framed on its own terms. */
export interface HoggieOffset {
    /** Horizontal center of the hog, as a percentage of the card's width. 0 is the left edge, 100 the right. */
    x?: number
    /** Share of the hog's own height hidden below the card's bottom edge. */
    y?: number
}

export interface ProductPushDisplay {
    /** Hoggie illustration shown at the bottom of the promo card (a PNG, via `pngHoggie`). Mutually
     * exclusive with `Icon` — a card shows one or the other. */
    Hoggie?: React.ComponentType<AssetSvgProps>
    /** Pre-rendered brand logo shown instead of a Hoggie, for surfaces that aren't catalog products.
     * The card positions and rotates it; the element carries its own size and color. */
    Icon?: JSX.Element
    /** Render `Icon` upright instead of the default slight rotation (the PostHog logomark reads wrong tilted). */
    iconUpright?: boolean
    /** Product brand color, used for the title and - mixed down - its highlight */
    accentColor: string
    /** Default promo copy, used when the campaign has no custom reason text */
    tagline: string
    /** Overrides the default framing of `Hoggie`, for illustrations that sit off-balance in their own bounds */
    hoggieOffset?: HoggieOffset
    /** Card title for a growth surface, which has no product catalog entry to resolve a name from */
    label?: string
    /** Destination the card links to. Absolute URL for external surfaces, in-app path otherwise. */
    href?: string
}

/** The parts of a display a card's hero draws: the title color and the illustration. */
export type ProductHeroDisplay = Pick<
    ProductPushDisplay,
    'Hoggie' | 'Icon' | 'iconUpright' | 'accentColor' | 'hoggieOffset'
>

const DEFAULT_HOGGIE_OFFSET: Required<HoggieOffset> = { x: 50, y: 22 }

/**
 * Presentational product "text + hog" promo: the product name highlighted in its brand color, a
 * blurb, and a Hoggie illustration running off the card's bottom edge. Shared by the nav
 * advertisement card and the welcome dialog's flagship-products showcase so both read as one
 * visual. The illustration is clipped by the caller's `overflow-hidden`. ``topRight`` is an
 * optional slot for a control next to the title (e.g. a dismiss button); the welcome showcase
 * leaves it empty.
 */
export function ProductHogHero({
    hero,
    title,
    text,
    topRight,
}: {
    hero: ProductHeroDisplay
    title: string
    text: React.ReactNode
    topRight?: JSX.Element
}): JSX.Element {
    const { x, y } = { ...DEFAULT_HOGGIE_OFFSET, ...hero.hoggieOffset }

    return (
        <div className="flex flex-col gap-1 px-2 pt-2">
            <div className="flex items-start justify-between gap-1">
                <strong
                    className="rounded-sm px-1 py-px text-sm leading-tight"
                    style={{
                        // Pulled towards the theme's text color so pale brand accents stay legible on
                        // light backgrounds and dark ones on the dark theme, without losing their hue.
                        color: `color-mix(in srgb, ${hero.accentColor} 78%, var(--color-text-primary))`,
                        backgroundColor: `color-mix(in srgb, ${hero.accentColor} 18%, transparent)`,
                    }}
                >
                    {title}
                </strong>
                {topRight}
            </div>
            <div className="text-secondary">{text}</div>
            {hero.Icon ? (
                // A surface has no hoggie: show its own logo toward the bottom-right, tilted by
                // default (uprighted for marks that read wrong at an angle, e.g. the PostHog logo).
                <div className="relative -mx-2 -mt-1 h-24 overflow-hidden" aria-hidden="true">
                    <div className={`absolute bottom-3 right-4 ${hero.iconUpright ? '' : 'rotate-[14deg]'}`}>
                        {hero.Icon}
                    </div>
                </div>
            ) : hero.Hoggie ? (
                // Pulled out of the card's horizontal padding so `x` is a share of the full card width
                <div className="relative -mx-2 -mt-1 h-32">
                    {/* Oversized rather than nudged down, so the part `y` hides below the edge does not
                        open an equal gap above the hog. */}
                    <hero.Hoggie
                        className="absolute top-0 w-auto max-w-none"
                        style={{ left: `${x}%`, height: `${100 / (1 - y / 100)}%`, transform: 'translateX(-50%)' }}
                        aria-hidden="true"
                    />
                </div>
            ) : null}
        </div>
    )
}

export function AdvertisementCard({
    title,
    text,
    hero,
    onClose,
}: {
    title: string
    text: React.ReactNode
    hero?: ProductHeroDisplay
    onClose?: () => void
}): JSX.Element {
    const { hideAdvertisement } = useActions(navPanelAdvertisementLogic)

    const dismissButton = (
        <LemonButton
            icon={<IconX className="text-muted" />}
            tooltip="Dismiss"
            tooltipPlacement="right"
            size="xxsmall"
            onClick={(e) => {
                e.preventDefault()
                e.stopPropagation()

                onClose?.()

                hideAdvertisement()
            }}
            noPadding
        />
    )

    return (
        // The gap to the nav footer's buttons belongs to the card, not the footer, so it goes away
        // with the card when there is nothing to advertise.
        <div className="mb-2 overflow-hidden rounded border bg-surface-primary text-xs shadow-sm transition-shadow hover:shadow-md">
            {hero ? (
                <ProductHogHero hero={hero} title={title} text={text} topRight={dismissButton} />
            ) : (
                <div className="flex flex-col gap-1 px-2 py-1.5">
                    <div className="flex items-start justify-between gap-2">
                        <strong>{title}</strong>
                        {dismissButton}
                    </div>
                    <div className="text-secondary">{text}</div>
                </div>
            )}
        </div>
    )
}
