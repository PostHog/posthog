import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useEffect } from 'react'

import { IconConfetti, IconX } from '@posthog/icons'
import { Button, Item, ItemActions, ItemContent, ItemDescription, ItemMedia, ItemTitle } from '@posthog/quill'

import { TodayWrappedDialog } from './TodayWrappedDialog'
import { todayWrappedLogic } from './todayWrappedLogic'

export function TodayWrappedBanner(): JSX.Element | null {
    const { bannerShown, wrapped } = useValues(todayWrappedLogic)
    const { openWrapped, dismissBanner } = useActions(todayWrappedLogic)

    useEffect(() => {
        if (bannerShown) {
            posthog.capture('today wrapped banner shown')
        }
    }, [bannerShown])

    if (!bannerShown || !wrapped) {
        return null
    }

    return (
        <>
            <Item variant="outline" className="mb-8" data-attr="today-wrapped-banner">
                <ItemMedia variant="icon">
                    <IconConfetti />
                </ItemMedia>
                {/* flex-1 has a zero basis, so the actions would never wrap and would squeeze the text on mobile. */}
                <ItemContent className="min-w-0 flex-[1_1_12rem]">
                    <ItemTitle>Your {wrapped.year} Wrapped</ItemTitle>
                    <ItemDescription className="line-clamp-none">
                        Max walks you through this project's year, one product at a time. It takes about two minutes.
                    </ItemDescription>
                </ItemContent>
                <ItemActions>
                    <Button
                        variant="primary"
                        size="sm"
                        onClick={() => openWrapped()}
                        data-attr="today-wrapped-banner-open"
                    >
                        Watch
                    </Button>
                    <Button
                        variant="link-muted"
                        size="icon-sm"
                        aria-label="Dismiss"
                        onClick={() => dismissBanner()}
                        data-attr="today-wrapped-banner-dismiss"
                    >
                        <IconX className="size-3.5" />
                    </Button>
                </ItemActions>
            </Item>
            <TodayWrappedDialog />
        </>
    )
}
