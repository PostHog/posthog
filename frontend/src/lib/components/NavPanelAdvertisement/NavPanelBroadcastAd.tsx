import { BindLogic, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { isExternalLink } from 'lib/utils/url'

import { BroadcastHtml } from './BroadcastHtml'
import { captureBroadcastCtaClicked, captureBroadcastEvent } from './navPanelAdEvents'
import { AdvertisementCard, BroadcastPayload, NavPanelPlacement, broadcastDismissKey } from './navPanelAdShared'
import { navPanelAdvertisementLogic } from './NavPanelAdvertisementLogic'
import { findProductPushDisplay } from './navPanelProductPushDisplay'

export function NavPanelBroadcastAd({
    broadcast,
    placement,
}: {
    broadcast: BroadcastPayload
    placement: NavPanelPlacement
}): JSX.Element | null {
    const logicProps = { dismissKey: broadcastDismissKey(broadcast) }
    const { hidden } = useValues(navPanelAdvertisementLogic(logicProps))
    const { broadcast: slug, productKey } = broadcast

    useEffect(() => {
        if (!hidden) {
            captureBroadcastEvent('shown', { broadcast: slug, productKey }, placement)
        }
    }, [slug, productKey, hidden, placement])

    if (hidden) {
        return null
    }

    return (
        <BindLogic logic={navPanelAdvertisementLogic} props={logicProps}>
            <AdvertisementCard
                title={broadcast.title}
                hero={findProductPushDisplay(broadcast.productKey)}
                text={
                    <div className="flex flex-col gap-2">
                        {broadcast.html ? <BroadcastHtml html={broadcast.html} /> : <div>{broadcast.text}</div>}
                        {broadcast.ctas?.length ? (
                            <div className="flex flex-wrap gap-1 pb-0.5">
                                {broadcast.ctas.map((cta, index) => (
                                    <LemonButton
                                        key={`${index}-${cta.href}`}
                                        type={index === 0 ? 'primary' : 'secondary'}
                                        size="xsmall"
                                        to={cta.href}
                                        targetBlank={isExternalLink(cta.href)}
                                        onClick={() => captureBroadcastCtaClicked(broadcast, cta, index, placement)}
                                        data-attr="nav-panel-broadcast-cta"
                                    >
                                        {cta.text}
                                    </LemonButton>
                                ))}
                            </div>
                        ) : null}
                    </div>
                }
                onClose={() => captureBroadcastEvent('dismissed', broadcast, placement)}
            />
        </BindLogic>
    )
}
