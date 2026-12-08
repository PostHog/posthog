import { deepEqual as equal } from 'fast-equals'
import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconFilter, IconRefresh } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { useMaxTool } from 'scenes/max/useMaxTool'
import { sessionRecordingSavedFiltersLogic } from 'scenes/session-recordings/filters/sessionRecordingSavedFiltersLogic'
import { useRecordingFiltersAssist } from 'scenes/session-recordings/filters/useRecordingFiltersAssist'

import { RecordingUniversalFilters } from '~/types'

import { FilterChips } from './FilterChips'
import { playlistFiltersLogic } from './playlistFiltersLogic'
import { stripSessionIds } from './playlistUtils'
import { QuillSaveFiltersModal } from './QuillSaveFiltersModal'
import { SavedFilterEditedBar } from './SavedFilterEditedBar'
import { SavedFilterSelect } from './SavedFilterSelect'
import { sessionRecordingsPlaylistLogic } from './sessionRecordingsPlaylistLogic'

function withoutSort(filters: RecordingUniversalFilters): Partial<RecordingUniversalFilters> {
    const { order: _order, order_direction: _direction, ...rest } = filters
    return stripSessionIds(rest)
}

export function ReplayFilterBar({
    filters,
    setFilters,
    totalFiltersCount,
    currentSessionRecordingId,
    onReload,
}: {
    filters: RecordingUniversalFilters
    setFilters: (filters: Partial<RecordingUniversalFilters>) => void
    totalFiltersCount?: number
    currentSessionRecordingId?: string
    onReload: () => void
}): JSX.Element {
    const { sessionRecordingsResponseLoading, defaultFilters } = useValues(sessionRecordingsPlaylistLogic)
    const { setIsFiltersExpanded } = useActions(playlistFiltersLogic)
    const { appliedSavedFilter, appliedSavedFilterFilters } = useValues(sessionRecordingSavedFiltersLogic)
    const { setAppliedSavedFilter } = useActions(sessionRecordingSavedFiltersLogic)
    const { applyFilters } = useRecordingFiltersAssist({ filters, setFilters, currentSessionRecordingId })
    useMaxTool({
        identifier: 'filter_session_recordings',
        context: { current_filters: filters, current_session_id: currentSessionRecordingId },
        callback: applyFilters,
        initialMaxPrompt: 'Show me recordings where ',
        suggestions: [
            'Show recordings of people who visited signup in the last 24 hours',
            'Show recordings showing user frustration',
            'Show recordings of people who faced bugs',
        ],
        onMaxOpen: () => setIsFiltersExpanded(false),
    })
    const [saveModalOpen, setSaveModalOpen] = useState(false)

    const edited = !!appliedSavedFilter && !equal(appliedSavedFilterFilters, stripSessionIds(filters))
    const filtersAreDefault = equal(withoutSort(filters), withoutSort(defaultFilters))
    // A reset elsewhere leaves the defaults behind. A saved filter with no conditions is the defaults too,
    // so it stays applied until the filters stop matching it.
    useEffect(() => {
        if (appliedSavedFilter && filtersAreDefault && edited) {
            setAppliedSavedFilter(null)
        }
    }, [appliedSavedFilter, filtersAreDefault, edited, setAppliedSavedFilter])

    return (
        <div data-quill className="flex flex-col gap-1 text-foreground">
            <div className="flex items-start gap-1" data-attr="list-filter-bar">
                <div className="flex flex-1 min-w-0 items-center gap-1 flex-wrap">
                    {/* Opens the filters dialog, so it is a plain button with no pressed state. */}
                    <Button
                        variant="outline"
                        size={totalFiltersCount ? 'default' : 'icon'}
                        onClick={() => setIsFiltersExpanded(true)}
                        tooltip="Add a filter"
                        aria-label="Add a filter"
                        data-attr="filter-recordings-button"
                    >
                        <IconFilter />
                        {totalFiltersCount ? <Badge>{totalFiltersCount}</Badge> : null}
                    </Button>
                    <SavedFilterSelect edited={edited} onSaveCurrent={() => setSaveModalOpen(true)} />
                    <FilterChips filters={filters} setFilters={setFilters} />
                </div>
                <Button
                    variant="outline"
                    size="icon"
                    className="shrink-0"
                    loading={sessionRecordingsResponseLoading}
                    onClick={onReload}
                    tooltip="Refresh list"
                    aria-label="Refresh list"
                    data-attr="refresh-recordings-list"
                >
                    <IconRefresh />
                </Button>
            </div>
            {edited && <SavedFilterEditedBar filters={filters} onSaveAsCopy={() => setSaveModalOpen(true)} />}
            <QuillSaveFiltersModal isOpen={saveModalOpen} setIsOpen={setSaveModalOpen} filters={filters} />
        </div>
    )
}
