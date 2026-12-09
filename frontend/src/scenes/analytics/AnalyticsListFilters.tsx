import { useActions, useValues } from 'kea'

import { AnalyticsBulkBar } from './AnalyticsBulkBar'
import { AnalyticsFilterMenu } from './AnalyticsFilterMenu'
import { analyticsListLogic } from './analyticsListLogic'
import { AnalyticsSearchInput } from './AnalyticsSearchInput'

/** Search, the one menu of the list's controls, and the actions for whatever rows are picked. */
export function AnalyticsListFilters(): JSX.Element {
    const { searchInput } = useValues(analyticsListLogic)
    const { setSearchInput } = useActions(analyticsListLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            <AnalyticsSearchInput
                value={searchInput}
                onChange={setSearchInput}
                label="Search analytics"
                placeholder="Search"
                dataAttr="analytics-list-search"
            />
            <AnalyticsFilterMenu />
            <AnalyticsBulkBar />
        </div>
    )
}
