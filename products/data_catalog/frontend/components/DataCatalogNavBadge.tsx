import { useValues } from 'kea'

import { IconTableOfContents } from '@posthog/icons'

import { IconWithCount } from 'lib/lemon-ui/icons'

import { dataCatalogAttentionLogic } from '../dataCatalogAttentionLogic'

export interface DataCatalogNavBadgeProps {
    className?: string
}

export function DataCatalogNavBadge({ className }: DataCatalogNavBadgeProps): JSX.Element {
    const { totalCount, hasFailures } = useValues(dataCatalogAttentionLogic)

    return (
        <IconWithCount
            count={totalCount}
            showZero={false}
            status={hasFailures ? 'danger' : 'primary'}
            className={className}
        >
            <IconTableOfContents />
        </IconWithCount>
    )
}
