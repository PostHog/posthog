import { useActions } from 'kea'

import {
    DropdownMenu,
    DropdownMenuContent,
    FilterClearItem,
    FilterMenuTrigger,
    FilterRadioSubMenu,
    FilterSearchSubMenu,
} from '@posthog/quill'

import { membersLogic } from '~/models/membersLogic'

import { ANY_NOTEBOOK_CREATOR, useNotebookCreatedByOptions } from '../NotebookSelectButton/useNotebookCreatedByOptions'
import { applyContainsFilter, containsTypeOptions } from './ContainsTypeFilter'
import { NotebooksListFilters } from './notebooksTableLogic'

export function QuillNotebooksFilterMenu({
    filters,
    setFilters,
    active,
    onClear,
}: {
    filters: NotebooksListFilters
    setFilters: (filters: Partial<NotebooksListFilters>) => void
    active: boolean
    onClear: () => void
}): JSX.Element {
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const createdByOptions = useNotebookCreatedByOptions()

    return (
        <DropdownMenu onOpenChange={(open) => open && ensureAllMembersLoaded()}>
            <FilterMenuTrigger active={active} dataAttr="notebooks-list-filter" />
            <DropdownMenuContent align="start" className="min-w-64">
                <FilterSearchSubMenu
                    label="Containing"
                    allLabel="Any content"
                    pluralNoun="types"
                    options={containsTypeOptions}
                    selected={filters.contains}
                    onChange={(contains) => applyContainsFilter(setFilters, contains)}
                    searchPlaceholder="Search content types"
                    emptyText="No matching content types"
                    dataAttr="notebooks-list-contains-filters"
                />
                <FilterRadioSubMenu
                    label="Created by"
                    options={createdByOptions}
                    value={filters.createdBy ?? ANY_NOTEBOOK_CREATOR}
                    defaultValue={ANY_NOTEBOOK_CREATOR}
                    onChange={(value) => setFilters({ createdBy: value === ANY_NOTEBOOK_CREATOR ? null : value })}
                    dataAttr="notebooks-list-created-by"
                />
                <FilterClearItem active={active} onClear={onClear} dataAttr="notebooks-list-filter-clear" />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
