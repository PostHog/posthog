import { useActions, useValues } from 'kea'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import type { MessagingFilterOptionApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingMessageFilter } from './MessagingMessageFilter'
import { MESSAGING_DATE_RANGES, MessagingDateRange, messagingOverviewLogic } from './messagingOverviewLogic'

export function MessagingOverviewToolbar({ options }: { options: MessagingFilterOptionApi[] }): JSX.Element {
    const { params } = useValues(messagingOverviewLogic)
    const { setDateRange } = useActions(messagingOverviewLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            <LemonSegmentedButton<MessagingDateRange>
                size="small"
                value={params.dateRange}
                onChange={setDateRange}
                options={MESSAGING_DATE_RANGES.map((range) => ({
                    value: range,
                    label: range,
                    'data-attr': `messaging-overview-date-range-${range}`,
                }))}
            />
            <MessagingMessageFilter options={options} />
        </div>
    )
}
