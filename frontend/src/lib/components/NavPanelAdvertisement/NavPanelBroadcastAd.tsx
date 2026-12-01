import { BindLogic, useValues } from 'kea'
import { Suspense, useEffect } from 'react'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { isExternalLink } from 'lib/utils/url'

import { captureBroadcastEvent } from './navPanelAdEvents'
import { AdvertisementCard, BroadcastPayload, NavPanelPlacement, broadcastDismissKey } from './navPanelAdShared'
import { navPanelAdvertisementLogic } from './NavPanelAdvertisementLogic'
import { findProductPushDisplay } from './navPanelProductPushDisplay'

// The sidebar ships with every logged-in page, so DOMPurify loads only when a broadcast has an html body.
const BroadcastHtml = lazyWithRetry(() =>
    import('./BroadcastHtml').then(({ BroadcastHtml }) => ({ default: BroadcastHtml }))
)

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
                        {broadcast.html ? (
                            <Suspense fallback={null}>
                                <BroadcastHtml html={broadcast.html} />
                            </Suspense>
                        ) : (
                            <div>{broadcast.text}</div>
                        )}
                        {broadcast.ctas?.length ? (
                            <div className="flex flex-wrap gap-1 pb-0.5">
                                {broadcast.ctas.map((cta, index) => (
                                    <LemonButton
                                        key={index}
                                        type={index === 0 ? 'primary' : 'secondary'}
                                        size="xsmall"
                                        to={cta.href}
                                        targetBlank={isExternalLink(cta.href)}
                                        onClick={() =>
                                            captureBroadcastEvent('ctaClicked', broadcast, placement, {
                                                cta_text: cta.text,
                                                cta_href: cta.href,
                                                cta_index: index,
                                            })
                                        }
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
