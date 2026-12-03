import posthog from 'posthog-js'

import { BroadcastCta, BroadcastPayload, NAV_PANEL_CARD_TYPE, NavPanelPlacement } from './navPanelAdShared'

// pinned: analytics event names in both maps. Renaming them breaks dashboards.
const BROADCAST_EVENTS = {
    shown: 'nav panel broadcast shown',
    dismissed: 'nav panel broadcast dismissed',
    ctaClicked: 'nav panel broadcast cta clicked',
} as const

const MCP_CARD_EVENTS = {
    shown: 'nav panel mcp card shown',
    dismissed: 'nav panel mcp card dismissed',
    commandCopied: 'nav panel mcp card command copied',
} as const

export function captureBroadcastEvent(
    action: keyof typeof BROADCAST_EVENTS,
    broadcast: Pick<BroadcastPayload, 'broadcast' | 'productKey'>,
    placement: NavPanelPlacement,
    extraProperties?: Record<string, unknown>
): void {
    posthog.capture(BROADCAST_EVENTS[action], {
        broadcast: broadcast.broadcast,
        card_type: NAV_PANEL_CARD_TYPE.BROADCAST,
        product_key: broadcast.productKey,
        placement,
        ...extraProperties,
    })
}

/**
 * Tracks on capture and on middle click because `LinkPrimitive` stops a Cmd or Ctrl click before `onClick`,
 * and those clicks still open the link.
 */
export function broadcastCtaClickHandlers(
    broadcast: Pick<BroadcastPayload, 'broadcast' | 'productKey'>,
    cta: BroadcastCta,
    ctaIndex: number,
    placement: NavPanelPlacement
): Pick<React.DOMAttributes<HTMLElement>, 'onClickCapture' | 'onAuxClick'> {
    const capture = (): void =>
        captureBroadcastEvent('ctaClicked', broadcast, placement, {
            cta_text: cta.text,
            cta_href: cta.href,
            cta_index: ctaIndex,
        })
    return {
        onClickCapture: capture,
        onAuxClick: (event) => {
            if (event.button === 1) {
                capture()
            }
        },
    }
}

export function captureMcpCardEvent(action: keyof typeof MCP_CARD_EVENTS, placement: NavPanelPlacement): void {
    posthog.capture(MCP_CARD_EVENTS[action], { card_type: NAV_PANEL_CARD_TYPE.MCP_CONNECT, placement })
}
