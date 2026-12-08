import { useActions, useValues } from 'kea'

import { Credenza, CredenzaContent, CredenzaHeader, CredenzaTitle } from '@posthog/quill'

import { RecordingUniversalFilters, UniversalFiltersGroup } from '~/types'

import { QuillReplayFiltersPanel } from '../filters/QuillReplayFiltersPanel'
import { playlistFiltersLogic } from './playlistFiltersLogic'

export function ReplayFiltersCredenza({
    filters,
    setFilters,
    applySavedFilter,
    resetFilters,
    totalFiltersCount,
    allowReplayHogQLFilters,
    pinnedFilters,
}: {
    filters: RecordingUniversalFilters
    setFilters: (filters: Partial<RecordingUniversalFilters>) => void
    applySavedFilter: (filters: Partial<RecordingUniversalFilters>) => void
    resetFilters: () => void
    totalFiltersCount?: number
    allowReplayHogQLFilters?: boolean
    pinnedFilters?: UniversalFiltersGroup
}): JSX.Element {
    const { isFiltersExpanded } = useValues(playlistFiltersLogic)
    const { setIsFiltersExpanded } = useActions(playlistFiltersLogic)

    return (
        <Credenza open={isFiltersExpanded} onOpenChange={setIsFiltersExpanded}>
            <CredenzaContent className="sm:max-w-200" data-attr="replay-filters-credenza">
                <CredenzaHeader>
                    <CredenzaTitle>Filter recordings</CredenzaTitle>
                </CredenzaHeader>
                <QuillReplayFiltersPanel
                    filters={filters}
                    setFilters={setFilters}
                    applySavedFilter={applySavedFilter}
                    resetFilters={resetFilters}
                    totalFiltersCount={totalFiltersCount}
                    allowReplayHogQLFilters={allowReplayHogQLFilters}
                    pinnedFilters={pinnedFilters}
                />
            </CredenzaContent>
        </Credenza>
    )
}
