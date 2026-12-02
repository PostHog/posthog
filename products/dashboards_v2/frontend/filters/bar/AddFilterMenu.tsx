import './AddFilterMenu.css'

import { useRef, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Popover,
    PopoverContent,
} from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { FilterDefinition } from '../filterDefinition'
import { type AddFilterOption, hasFilterOn } from '../filterSpec'

function addable(
    filters: SavedFilter[],
    kinds: FilterDefinition[]
): { items: (AddFilterOption & { type: string })[]; pickers: FilterDefinition[] } {
    return {
        // A breakdown has its own button in the row.
        items: kinds
            .filter((kind) => !kind.splits)
            .flatMap(({ type, addFilterOptions }) => addFilterOptions.map((item) => ({ type, ...item })))
            .filter(({ create }) => !hasFilterOn(filters, create(), kinds)),
        pickers: kinds.filter((type) => type.Picker && type.pickerLabel),
    }
}

export function AddFilterMenu({
    filters,
    kinds,
    onAdd,
    suggested,
}: {
    filters: SavedFilter[]
    kinds: FilterDefinition[]
    /** Adds a new filter to the dashboard. Left out, the menu only offers the dashboard's own filters. */
    onAdd?: (filter: Omit<SavedFilter, 'id'>) => void
    /** The dashboard's filters with no value yet, which the menu offers before any new one. */
    suggested?: { filters: SavedFilter[]; onPick: (id: string) => void }
}): JSX.Element | null {
    const triggerRef = useRef<HTMLButtonElement>(null)
    const [picking, setPicking] = useState<FilterDefinition | null>(null)
    // A filter the dashboard already has is offered under "Suggested" or already shows, so it isn't listed again.
    const { items, pickers } = onAdd ? addable(filters, kinds) : { items: [], pickers: [] }
    const offered = suggested?.filters ?? []
    if (items.length === 0 && pickers.length === 0 && offered.length === 0) {
        return null
    }
    const disabledReason = (filter: Omit<SavedFilter, 'id'>): string | undefined =>
        hasFilterOn(filters, filter, kinds) ? 'Already added' : undefined
    const Picker = picking?.Picker
    return (
        <>
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={<Button ref={triggerRef} size="sm" variant="outline" data-attr="dashboard-v2-add-filter" />}
                >
                    <IconPlus />
                    Filter
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start">
                    {offered.length > 0 && (
                        <>
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Suggested</DropdownMenuLabel>
                                {offered.map((filter) => (
                                    <DropdownMenuItem
                                        key={filter.id}
                                        data-attr="dashboard-v2-add-saved-filter"
                                        onClick={() => suggested?.onPick(filter.id)}
                                    >
                                        {filter.label ?? filter.type}
                                    </DropdownMenuItem>
                                ))}
                            </DropdownMenuGroup>
                            {items.length + pickers.length > 0 && <DropdownMenuSeparator />}
                        </>
                    )}
                    {items.length > 0 && (
                        <DropdownMenuGroup>
                            <DropdownMenuLabel>More filters</DropdownMenuLabel>
                            {items.map(({ type, label, create }) => {
                                const filter = create()
                                return (
                                    <DropdownMenuItem key={`${type}-${label}`} onClick={() => onAdd?.(filter)}>
                                        {label}
                                    </DropdownMenuItem>
                                )
                            })}
                        </DropdownMenuGroup>
                    )}
                    {pickers.length > 0 && items.length > 0 && <DropdownMenuSeparator />}
                    {pickers.map((type) => (
                        <DropdownMenuItem
                            key={`${type.type}-picker`}
                            data-attr="dashboard-v2-add-filter-picker"
                            onClick={() => setPicking(type)}
                        >
                            {type.pickerLabel}
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuContent>
            </DropdownMenu>
            <Popover open={!!Picker} onOpenChange={(open) => !open && setPicking(null)}>
                <PopoverContent anchor={triggerRef} align="start" className="AddFilterMenu__popover">
                    {Picker && (
                        <Picker
                            filters={filters}
                            onPick={(filter) => {
                                setPicking(null)
                                if (!disabledReason(filter)) {
                                    onAdd?.(filter)
                                }
                            }}
                            onClose={() => setPicking(null)}
                        />
                    )}
                </PopoverContent>
            </Popover>
        </>
    )
}
