import { useActions } from 'kea'

import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    FilterMenuTrigger,
} from '@posthog/quill'

import { TodayRecentRadioSubmenu } from '~/layout/today/TodayRecentRadioSubmenu'
import { membersLogic } from '~/models/membersLogic'

import { ANY_NOTEBOOK_CREATOR as ANY_USER, useNotebookCreatedByOptions } from './useNotebookCreatedByOptions'

/** The notebook picker's filters, laid out like the rail's: one row per filter, and a way to clear them. */
export function QuillNotebookFilterMenu({
    createdBy,
    setCreatedBy,
}: {
    /** The creator's user uuid, or null for anyone. */
    createdBy: string | null
    setCreatedBy: (userUuid: string | null) => void
}): JSX.Element {
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const createdByOptions = useNotebookCreatedByOptions()

    return (
        <DropdownMenu onOpenChange={(open) => open && ensureAllMembersLoaded()}>
            <FilterMenuTrigger active={createdBy !== null} dataAttr="notebooks-select-button-filter" />
            <DropdownMenuContent align="end" className="min-w-56">
                <TodayRecentRadioSubmenu
                    label="Created by"
                    options={createdByOptions}
                    value={createdBy ?? ANY_USER}
                    defaultValue={ANY_USER}
                    onChange={(value) => setCreatedBy(value === ANY_USER ? null : value)}
                    dataAttr="notebooks-select-button-created-by"
                />
                {createdBy !== null && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem
                            variant="destructive"
                            onClick={() => setCreatedBy(null)}
                            data-attr="notebooks-select-button-filter-clear"
                        >
                            Clear filters
                        </DropdownMenuItem>
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
