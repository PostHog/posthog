import { useActions, useValues } from 'kea'

import {
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    FilterClearItem,
    FilterMenuTrigger,
} from '@posthog/quill'

import { TODAY_FOR_YOU_SOURCES } from './todayForYouSources'
import { todayForYouSourcesLogic } from './todayForYouSourcesLogic'

export function TodayForYouFilterMenu(): JSX.Element {
    const { availableSources, shownSources, sourcesFiltered } = useValues(todayForYouSourcesLogic)
    const { toggleSource, showAllSources } = useActions(todayForYouSourcesLogic)

    return (
        <DropdownMenu>
            <FilterMenuTrigger active={sourcesFiltered} dataAttr="today-for-you-filter" />
            <DropdownMenuContent align="end">
                {TODAY_FOR_YOU_SOURCES.filter((spec) => availableSources.includes(spec.source)).map((spec) => (
                    <DropdownMenuCheckboxItem
                        key={spec.source}
                        checked={shownSources.includes(spec.source)}
                        onCheckedChange={() => toggleSource(spec.source)}
                        data-attr={`today-for-you-filter-${spec.source}`}
                    >
                        {spec.label}
                    </DropdownMenuCheckboxItem>
                ))}
                <FilterClearItem
                    active={sourcesFiltered}
                    onClear={showAllSources}
                    dataAttr="today-for-you-filter-clear"
                />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
