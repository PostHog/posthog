import { useValues } from 'kea'
import posthog from 'posthog-js'

import * as explorerPng from '@posthog/brand/hoggies/png/explorer'
import { LemonBanner, Link } from '@posthog/lemon-ui'
import { PostHogCaptureOnViewed } from '@posthog/react'

import { pngHoggie } from 'lib/brand/hoggies'
import { lemonBannerLogic } from 'lib/lemon-ui/LemonBanner/lemonBannerLogic'

const HedgehogExplorer = pngHoggie(explorerPng)

// Pinned: a localStorage key. Renaming it shows the banner again to everyone who closed it.
const FIELD_GUIDE_DISMISS_KEY = 'replay-vision-field-guide-callout'

export function FieldGuideBanner(): JSX.Element | null {
    const { isDismissed } = useValues(lemonBannerLogic({ dismissKey: FIELD_GUIDE_DISMISS_KEY }))

    // A dismissed LemonBanner renders null but the viewed tracker would still fire, skewing impressions
    if (isDismissed) {
        return null
    }

    return (
        <PostHogCaptureOnViewed name="replay-vision-field-guide-banner-shown">
            <LemonBanner
                type="info"
                dismissKey={FIELD_GUIDE_DISMISS_KEY}
                onClose={() => posthog.capture('replay-vision-field-guide-banner-dismissed')}
                // Negative margins let the hog overflow the banner edges without making the banner taller.
                // z-10 draws it over the border of a banner above. It hides in a narrow banner to keep the text width.
                icon={
                    <HedgehogExplorer className="hidden @lg:block pointer-events-none relative z-10 w-36 h-36 -mt-16 -mb-14 shrink-0" />
                }
            >
                <p>
                    <span className="font-semibold">Meet the 10 species living in your replays.</span> A naturalist's{' '}
                    <Link
                        to="https://posthog.com/field-guide"
                        target="_blank"
                        data-attr="replay-vision-field-guide-banner-link"
                    >
                        field guide
                    </Link>{' '}
                    to the rage-clickers, tab-hoppers, and other wild users you'll spot in user recordings.
                </p>
            </LemonBanner>
        </PostHogCaptureOnViewed>
    )
}
