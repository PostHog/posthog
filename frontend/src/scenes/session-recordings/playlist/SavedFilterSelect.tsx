import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconChevronDown, IconFilter } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { sessionRecordingSavedFiltersLogic } from 'scenes/session-recordings/filters/sessionRecordingSavedFiltersLogic'

import { SessionRecordingPlaylistType } from '~/types'

import { playlistFiltersLogic } from './playlistFiltersLogic'
import { stripSessionIds } from './playlistUtils'
import { asUniversalFilters, sessionRecordingsPlaylistLogic } from './sessionRecordingsPlaylistLogic'

const ALL_RECORDINGS = 'all'

const savedFilterName = (filter: SessionRecordingPlaylistType): string =>
    filter.name || filter.derived_name || 'Unnamed'

export function SavedFilterSelect({
    edited,
    onSaveCurrent,
}: {
    edited: boolean
    onSaveCurrent: () => void
}): JSX.Element {
    const { savedFilters, appliedSavedFilter } = useValues(sessionRecordingSavedFiltersLogic)
    const { setAppliedSavedFilter, loadSavedFiltersIfNeeded } = useActions(sessionRecordingSavedFiltersLogic)
    const { resetFilters, applySavedFilter } = useActions(sessionRecordingsPlaylistLogic)
    const { setIsFiltersExpanded, setActiveFilterTab } = useActions(playlistFiltersLogic)

    useEffect(() => {
        loadSavedFiltersIfNeeded()
    }, [loadSavedFiltersIfNeeded])

    const onValueChange = (value: string): void => {
        if (value === ALL_RECORDINGS) {
            resetFilters()
            setAppliedSavedFilter(null)
            return
        }
        const filter = savedFilters.results.find((candidate) => candidate.short_id === value)
        const universal = filter && asUniversalFilters(filter.filters)
        if (!filter || !universal) {
            return
        }
        applySavedFilter(stripSessionIds(universal))
        setAppliedSavedFilter(filter)
    }

    // Picking a filter is a value and the last two rows are actions, so this is a menu with a radio group.
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={<Button variant="outline" className="max-w-60" data-attr="list-saved-filter-select" />}
            >
                {appliedSavedFilter && <IconFilter />}
                <span className="truncate">
                    {appliedSavedFilter
                        ? `${savedFilterName(appliedSavedFilter)}${edited ? ' (edited)' : ''}`
                        : 'All recordings'}
                </span>
                <IconChevronDown />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
                <DropdownMenuRadioGroup
                    value={appliedSavedFilter?.short_id ?? ALL_RECORDINGS}
                    onValueChange={(value) => onValueChange(value as string)}
                >
                    <DropdownMenuRadioItem value={ALL_RECORDINGS} closeOnClick data-attr="list-saved-filter-reset">
                        All recordings
                    </DropdownMenuRadioItem>
                    {savedFilters.results.length > 0 && (
                        <>
                            <DropdownMenuSeparator />
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Saved filters</DropdownMenuLabel>
                                {savedFilters.results.map((filter) => (
                                    <DropdownMenuRadioItem
                                        key={filter.short_id}
                                        value={filter.short_id}
                                        closeOnClick
                                        data-attr="list-saved-filter-apply"
                                    >
                                        {savedFilterName(filter)}
                                    </DropdownMenuRadioItem>
                                ))}
                            </DropdownMenuGroup>
                        </>
                    )}
                </DropdownMenuRadioGroup>
                <DropdownMenuSeparator />
                <DropdownMenuItem onClick={onSaveCurrent} data-attr="list-saved-filter-save">
                    Save current filters…
                </DropdownMenuItem>
                <DropdownMenuItem
                    onClick={() => {
                        setActiveFilterTab('saved')
                        setIsFiltersExpanded(true)
                    }}
                    data-attr="list-saved-filter-manage"
                >
                    Manage saved filters
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
