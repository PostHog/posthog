import { useActions, useValues } from 'kea'

import { DropdownMenu, DropdownMenuContent, FilterClearItem, FilterMenuTrigger } from '@posthog/quill'

import { QuillCreatedBySubMenu } from 'lib/components/QuillCreatedBySubMenu'
import { QuillTagsFilterSubMenu } from 'lib/components/QuillTagsFilterSubMenu'

import { membersLogic } from '~/models/membersLogic'

import { actionsLogic } from '../logics/actionsLogic'

export function QuillActionsFilterMenu(): JSX.Element {
    const { filters } = useValues(actionsLogic)
    const { setFilters } = useActions(actionsLogic)
    const { ensureAllMembersLoaded } = useActions(membersLogic)

    const active = filters.createdBy.length > 0 || filters.tags.length > 0

    return (
        <DropdownMenu
            onOpenChange={(open) => {
                if (open && filters.createdBy.length > 0) {
                    ensureAllMembersLoaded()
                }
            }}
        >
            <FilterMenuTrigger active={active} dataAttr="actions-filter" />
            <DropdownMenuContent align="start" className="min-w-64">
                <QuillCreatedBySubMenu
                    idKey="id"
                    selected={filters.createdBy.map(String)}
                    onChange={(values) => setFilters({ createdBy: values.map(Number) })}
                    dataAttr="actions-filter-created-by"
                    optionDataAttr="actions-filter-created-by-option"
                />
                <QuillTagsFilterSubMenu
                    logicKey="actions-tags"
                    selected={filters.tags}
                    onChange={(tags) => setFilters({ tags })}
                    dataAttr="actions-filter-tags"
                    optionDataAttr="actions-filter-tags-option"
                />
                <FilterClearItem
                    active={active}
                    onClear={() => setFilters({ createdBy: [], tags: [] })}
                    dataAttr="actions-filter-clear"
                />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
