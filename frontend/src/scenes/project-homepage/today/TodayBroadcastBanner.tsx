import { useValues } from 'kea'
import { useEffect } from 'react'

import { IconExternal, IconMegaphone } from '@posthog/icons'
import { Button, Item, ItemActions, ItemContent, ItemDescription, ItemMedia, ItemTitle } from '@posthog/quill'

import { BroadcastHtml } from 'lib/components/NavPanelAdvertisement/BroadcastHtml'
import { captureBroadcastEvent } from 'lib/components/NavPanelAdvertisement/navPanelAdEvents'
import {
    BroadcastPayload,
    NAV_PANEL_PLACEMENT,
    broadcastDismissKey,
} from 'lib/components/NavPanelAdvertisement/navPanelAdShared'
import { navPanelAdvertisementLogic } from 'lib/components/NavPanelAdvertisement/NavPanelAdvertisementLogic'
import { findProductPushDisplay } from 'lib/components/NavPanelAdvertisement/navPanelProductPushDisplay'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { isExternalLink } from 'lib/utils/url'

import { TodayPromoDismissButton } from './TodayPromoDismissButton'

export function TodayBroadcastBanner({ broadcast }: { broadcast: BroadcastPayload }): JSX.Element | null {
    const dismissKey = broadcastDismissKey(broadcast)
    const { hidden } = useValues(navPanelAdvertisementLogic({ dismissKey }))
    const { broadcast: slug, productKey } = broadcast
    const Hoggie = findProductPushDisplay(productKey)?.Hoggie

    useEffect(() => {
        if (!hidden) {
            captureBroadcastEvent('shown', { broadcast: slug, productKey }, NAV_PANEL_PLACEMENT.TODAY_HOME)
        }
    }, [slug, productKey, hidden])

    if (hidden) {
        return null
    }

    return (
        <Item variant="outline" className="mb-8" data-attr="today-broadcast-banner">
            {/* Pinned to the top because quill only top-aligns media next to an ItemDescription, and an HTML body has none. */}
            <ItemMedia variant={Hoggie ? 'default' : 'icon'} className="self-start">
                {Hoggie ? <Hoggie className="h-12 w-auto" aria-hidden="true" /> : <IconMegaphone />}
            </ItemMedia>
            <ItemContent className="min-w-0">
                <ItemTitle>{broadcast.title}</ItemTitle>
                {broadcast.html ? (
                    // ItemDescription renders a <p>, which cannot hold the paragraphs and lists of an HTML body.
                    <BroadcastHtml html={broadcast.html} className="text-xs text-muted-foreground" />
                ) : (
                    <ItemDescription className="line-clamp-none">{broadcast.text}</ItemDescription>
                )}
            </ItemContent>
            <ItemActions>
                {broadcast.ctas?.map((cta, index) => {
                    const external = isExternalLink(cta.href)
                    return (
                        <Button
                            key={index}
                            variant={index === 0 ? 'primary' : 'outline'}
                            size="sm"
                            nativeButton={false}
                            render={<LinkPrimitive to={cta.href} target={external ? '_blank' : undefined} />}
                            onClick={() =>
                                captureBroadcastEvent('ctaClicked', broadcast, NAV_PANEL_PLACEMENT.TODAY_HOME, {
                                    cta_text: cta.text,
                                    cta_href: cta.href,
                                    cta_index: index,
                                })
                            }
                            data-attr="today-broadcast-banner-cta"
                        >
                            {cta.text}
                            {external ? <IconExternal /> : null}
                        </Button>
                    )
                })}
                <TodayPromoDismissButton
                    dismissKey={dismissKey}
                    onDismiss={() => captureBroadcastEvent('dismissed', broadcast, NAV_PANEL_PLACEMENT.TODAY_HOME)}
                    dataAttr="today-broadcast-banner-dismiss"
                />
            </ItemActions>
        </Item>
    )
}
