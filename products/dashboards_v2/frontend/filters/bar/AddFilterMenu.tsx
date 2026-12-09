import './AddFilterMenu.css'

import { Fragment, useRef, useState } from 'react'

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
import { type AddFilterOption, findFilterOn, hasFilterOn } from '../filterSpec'

function addable(
    filters: SavedFilter[],
    kinds: FilterDefinition[]
): { items: (AddFilterOption & { type: string; group?: string })[]; pickers: FilterDefinition[] } {
    return {
        // A breakdown has its own button in the row.
        items: kinds
            .filter((kind) => !kind.splits)
            .flatMap(({ type, addFilterOptions, addMenuGroup }) =>
                addFilterOptions.map((item) => ({ type, group: addMenuGroup, ...item }))
            )
            .filter(({ create }) => !hasFilterOn(filters, create(), kinds)),
        pickers: kinds.filter((type) => type.Picker && type.pickerLabel),
    }
}

export function AddFilterMenu({
    filters,
    kinds,
    onAdd,
    suggested,
    onPickExisting,
}: {
    filters: SavedFilter[]
    kinds: FilterDefinition[]
    /**
     * Adds a new filter to the dashboard, with the value picked along with it if any. Left out, the menu only offers
     * the dashboard's own filters.
     */
    onAdd?: (filter: Omit<SavedFilter, 'id'>, value?: unknown) => void
    /** The dashboard's filters with no value yet, which the menu offers before any new one. */
    suggested?: { filters: SavedFilter[]; onPick: (id: string) => void }
    /** A picker picked a field the dashboard already filters on, so the pick goes to that filter instead of a new one. */
    onPickExisting?: (id: string, value?: unknown) => void
}): JSX.Element | null {
    const triggerRef = useRef<HTMLButtonElement>(null)
    const [picking, setPicking] = useState<FilterDefinition | null>(null)
    // A filter the dashboard already has is offered under "Suggested" or already shows, so it isn't listed again.
    const { items: all, pickers } = onAdd ? addable(filters, kinds) : { items: [], pickers: [] }
    const items = all.filter((item) => !item.group)
    const groups = [...new Set(all.flatMap((item) => (item.group ? [item.group] : [])))]
    const offered = suggested?.filters ?? []
    if (all.length === 0 && pickers.length === 0 && offered.length === 0) {
        return null
    }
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
                    {groups.map((group) => (
                        <Fragment key={group}>
                            {(items.length > 0 || pickers.length > 0) && <DropdownMenuSeparator />}
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>{group}</DropdownMenuLabel>
                                {all
                                    .filter((item) => item.group === group)
                                    .map(({ type, label, create }) => (
                                        <DropdownMenuItem key={`${type}-${label}`} onClick={() => onAdd?.(create())}>
                                            {label}
                                        </DropdownMenuItem>
                                    ))}
                            </DropdownMenuGroup>
                        </Fragment>
                    ))}
                </DropdownMenuContent>
            </DropdownMenu>
            <Popover open={!!Picker} onOpenChange={(open) => !open && setPicking(null)}>
                <PopoverContent anchor={triggerRef} align="start" className="AddFilterMenu__popover">
                    {Picker && (
                        <Picker
                            filters={filters}
                            onPick={(filter, value) => {
                                setPicking(null)
                                const existing = findFilterOn(filters, filter, kinds)
                                if (existing) {
                                    onPickExisting?.(existing.id, value)
                                } else {
                                    onAdd?.(filter, value)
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
