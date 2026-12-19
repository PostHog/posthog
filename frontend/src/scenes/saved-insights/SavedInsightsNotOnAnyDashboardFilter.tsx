import posthog from 'posthog-js'

import { IconDashboard } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { SavedInsightFilters } from 'scenes/saved-insights/savedInsightsLogic'

export function SavedInsightsNotOnAnyDashboardFilter({
    notOnAnyDashboard,
    setFilters,
    borderless,
}: {
    notOnAnyDashboard: boolean | undefined | null
    setFilters: (filters: Partial<SavedInsightFilters>) => void
    borderless: boolean
}): JSX.Element {
    return (
        <LemonButton
            type="secondary"
            status={borderless && !notOnAnyDashboard ? 'alt' : 'default'}
            active={notOnAnyDashboard || false}
            onClick={() => {
                setFilters({ notOnAnyDashboard: !notOnAnyDashboard })
                posthog.capture('saved insights filtered', {
                    filter_type: 'not_on_any_dashboard',
                    value: !notOnAnyDashboard,
                })
            }}
            size="small"
            icon={<IconDashboard />}
            tooltip="Show only insights that are not on any dashboard"
        >
            Not on any dashboard
        </LemonButton>
    )
}
