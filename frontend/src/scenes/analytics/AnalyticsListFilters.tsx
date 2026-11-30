import { useActions, useValues } from 'kea'

import { QuillSearchInput } from 'lib/components/QuillSearchInput'

import { AnalyticsFilterMenu } from './AnalyticsFilterMenu'
import { analyticsListLogic } from './analyticsListLogic'

/** Search, and beside it the one menu of the list's controls. */
export function AnalyticsListFilters(): JSX.Element {
    const { searchInput } = useValues(analyticsListLogic)
    const { setSearchInput } = useActions(analyticsListLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            <QuillSearchInput
                value={searchInput}
                onChange={setSearchInput}
                label="Search analytics"
                placeholder="Search"
                dataAttr="analytics-list-search"
            />
            <AnalyticsFilterMenu />
        </div>
    )
}
