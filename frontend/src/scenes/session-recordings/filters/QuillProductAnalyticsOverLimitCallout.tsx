import { useValues } from 'kea'

import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription } from '@posthog/quill'
import { PostHogCaptureOnViewed } from '@posthog/react'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { billingLogic } from 'lib/logic/billing/billingLogic'
import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'

export function QuillProductAnalyticsOverLimitCallout(): JSX.Element | null {
    const { isProductAtOrOverUsageLimit } = useValues(billingLogic)

    if (!isProductAtOrOverUsageLimit(ProductKey.PRODUCT_ANALYTICS)) {
        return null
    }

    return (
        <PostHogCaptureOnViewed name="replay-filters-pa-over-limit-banner-shown">
            <Callout tone="warning">
                <CalloutContent>
                    <CalloutDescription>
                        Session recordings are filtered using your events. While you've reached the Product analytics
                        limit, new events aren't processed, so recent recordings may not show up when you filter.{' '}
                        <LinkPrimitive
                            to="https://posthog.com/docs/session-replay/troubleshooting#unable-to-filter-by-user-or-page-properties"
                            target="_blank"
                        >
                            Learn more
                        </LinkPrimitive>
                    </CalloutDescription>
                </CalloutContent>
                <CalloutActions>
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.organizationBilling([ProductKey.PRODUCT_ANALYTICS])} />}
                        data-attr="replay-filters-pa-over-limit-banner-cta"
                    >
                        Increase billing limit
                    </Button>
                </CalloutActions>
            </Callout>
        </PostHogCaptureOnViewed>
    )
}
