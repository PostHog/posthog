import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { RecordingUniversalFilters } from '~/types'

import { playlistFiltersLogic } from '../playlist/playlistFiltersLogic'
import { stripSessionIds } from '../playlist/playlistUtils'
import { sessionRecordingSavedFiltersLogic } from './sessionRecordingSavedFiltersLogic'

/** Applies a saved filter picked from the filter search, which only queues it, and returns to the filters tab. */
export function usePendingSavedFilterApplication(
    applyFilters: (filters: Partial<RecordingUniversalFilters>) => void
): void {
    const { pendingFilterApplication } = useValues(sessionRecordingSavedFiltersLogic)
    const { setAppliedSavedFilter, clearPendingFilterApplication } = useActions(sessionRecordingSavedFiltersLogic)
    const { setActiveFilterTab } = useActions(playlistFiltersLogic)

    useEffect(() => {
        if (!pendingFilterApplication) {
            return
        }

        if (pendingFilterApplication.filters) {
            applyFilters(stripSessionIds(pendingFilterApplication.filters as Partial<RecordingUniversalFilters>))
            setAppliedSavedFilter(pendingFilterApplication)
            setActiveFilterTab('filters')
        }

        clearPendingFilterApplication()
    }, [
        pendingFilterApplication,
        applyFilters,
        setActiveFilterTab,
        setAppliedSavedFilter,
        clearPendingFilterApplication,
    ])
}
