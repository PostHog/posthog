import posthog from 'posthog-js'

import { LemonButton } from '@posthog/lemon-ui'

import { IconLink } from 'lib/lemon-ui/icons'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'

export function BillingProductLinkButton({ productType }: { productType: string }): JSX.Element {
    // Billing product types are typed as plain strings, but they are the same values as ProductKey.
    const url = urls.organizationBilling([productType as ProductKey])

    return (
        <LemonButton
            icon={<IconLink />}
            size="xsmall"
            to={url}
            tooltip="Copy link to this section"
            aria-label="Copy link to this section"
            data-attr={`billing-product-copy-link-${productType}`}
            onClick={(e) => {
                e.preventDefault()
                void copyToClipboard(urls.absolute(url), 'link')
                // pinned: analytics event name - renaming breaks dashboards
                posthog.capture('billing product link copied', { product_type: productType })
            }}
        />
    )
}
