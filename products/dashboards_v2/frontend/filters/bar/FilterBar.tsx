import './FilterBar.css'

import { useLayoutEffect, useRef, useState } from 'react'

import { IconChevronDown, IconFilter, IconLock } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Separator, Text } from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { FilterDefinition } from '../filterDefinition'
import { activeFirst, clearedValue, filterValue } from '../filtersContext'
import { findFilterKind } from '../filterSpec'
import { AddFilterMenu } from './AddFilterMenu'
import { FilterPill } from './FilterPill'

export type FilterBarProps = {
    filters: SavedFilter[]
    kinds: FilterDefinition[]
    values: Record<string, unknown>
    onValueChange: (id: string, value: unknown) => void
    onAdd?: (filter: Omit<SavedFilter, 'id'>) => void
    onRemove?: (id: string) => void
    onUpdate?: (id: string, change: { label?: string; config: unknown }) => void
    /** Pins a filter to the bar or moves it back into its menu. */
    onPlace?: (id: string, placement: 'bar' | 'menu') => void
    /** Whether this person can change locked filters. Left out, locked filters can't be changed. */
    canChangeLocked?: boolean
    /** Opens where locks are changed. Left out, the bar has no lock button. */
    onLockClick?: () => void
    /** Puts dashboard filter management in the saved filters menu. */
    compact?: boolean
}

/**
 * The default arrangement of the filter pieces: one "N filters" button that opens every filter, with the add filter
 * menu inside. A page that wants another layout composes `FilterPill` and `AddFilterMenu` itself.
 */
export function FilterBar({
    filters,
    kinds,
    values,
    onValueChange,
    onAdd,
    onRemove,
    onUpdate,
    onPlace,
    canChangeLocked,
    onLockClick,
    compact,
}: FilterBarProps): JSX.Element | null {
    const [open, setOpen] = useState(false)
    const [variablesOpen, setVariablesOpen] = useState(false)
    // A filter this bar just added stays on the bar with its picker open until it has a value. Undo or redo bringing
    // a filter back does not count as added here.
    const [pendingId, setPendingId] = useState<string | null>(null)
    const addedHere = useRef(false)
    const knownIds = useRef(new Set(filters.map((filter) => filter.id)))
    useLayoutEffect(() => {
        if (addedHere.current) {
            const added = filters.find((filter) => !knownIds.current.has(filter.id))
            if (added) {
                setPendingId(added.id)
            }
        }
        knownIds.current = new Set(filters.map((filter) => filter.id))
        addedHere.current = false
    }, [filters])

    const pendingHasValue = pendingId !== null && filterValue(values, pendingId) !== undefined
    useLayoutEffect(() => {
        if (pendingHasValue) {
            setPendingId(null)
        }
    }, [pendingHasValue])
    // Clear all remounts the pills, so an editor holding drafts of the cleared value starts again from nothing.
    const [cleared, setCleared] = useState(0)

    const isPinned = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.pinned
    const pinned = filters.filter(isPinned)
    const isInput = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.input
    const isOnBar = (filter: SavedFilter): boolean => (filter.placement ?? (isInput(filter) ? 'bar' : 'menu')) === 'bar'
    const variables = filters.filter(isInput)
    const onBar = filters.filter((filter) => !isPinned(filter) && isOnBar(filter))
    const offBar = variables.filter((filter) => !isOnBar(filter))
    const pills = filters.filter((filter) => !isPinned(filter) && !isInput(filter) && !isOnBar(filter))
    const pending = pills.find((filter) => filter.id === pendingId && !pendingHasValue)
    // A filter with no value yet waits in the add menu, so the list shows only what narrows the panels.
    const hasValue = (filter: SavedFilter): boolean => filterValue(values, filter.id) !== undefined
    const listed = activeFirst(pills, values).filter((filter) => filter !== pending && hasValue(filter))
    const unset = pills.filter((filter) => filter !== pending && !hasValue(filter))
    if (filters.length === 0 && !onAdd) {
        return null
    }

    const pill = (filter: SavedFilter): JSX.Element => (
        <FilterPill
            key={`${filter.id}-${cleared}`}
            filter={filter}
            kinds={kinds}
            value={filterValue(values, filter.id)}
            onChange={(value) => onValueChange(filter.id, value)}
            // A pinned filter, such as the time range, always shows, so it has nothing to remove.
            onRemove={onRemove && !isPinned(filter) ? () => onRemove(filter.id) : undefined}
            placement={
                onPlace && !isPinned(filter)
                    ? { pinned: isOnBar(filter), onChange: (next) => onPlace(filter.id, next ? 'bar' : 'menu') }
                    : undefined
            }
            onUpdate={onUpdate && ((change) => onUpdate(filter.id, change))}
            others={filters.filter((other) => other.id !== filter.id)}
            canChangeLocked={canChangeLocked}
            defaultOpen={filter.id === pendingId && !pendingHasValue}
        />
    )
    const lockButton = onLockClick && filters.some((filter) => filter.locked) && (
        <Button
            size="icon-sm"
            variant="outline"
            tooltip="Some filters are locked for people with read-only access"
            aria-label="Lock filters"
            data-attr="dashboard-v2-lock-filters-button"
            onClick={onLockClick}
        >
            <IconLock />
        </Button>
    )
    const addMenu = (
        <AddFilterMenu
            label={compact ? 'Add to dashboard' : undefined}
            filters={filters}
            kinds={kinds}
            onAdd={
                onAdd &&
                ((filter) => {
                    addedHere.current = true
                    setOpen(false)
                    onAdd(filter)
                })
            }
            suggested={
                !compact
                    ? {
                          filters: unset,
                          onPick: (id) => {
                              setOpen(false)
                              setPendingId(id)
                          },
                      }
                    : undefined
            }
        />
    )

    const variablesButton = offBar.length > 0 && (
        <Popover open={variablesOpen} onOpenChange={setVariablesOpen}>
            <PopoverTrigger
                render={<Button size="sm" variant="outline" data-attr="dashboard-v2-more-variables-trigger" />}
            >
                <span>{onBar.length > 0 ? `+${offBar.length} variables` : 'Variables'}</span>
                <IconChevronDown />
            </PopoverTrigger>
            <PopoverContent align="start" className="FilterBar__popover gap-0">
                <div className="FilterBar__list">{offBar.map(pill)}</div>
            </PopoverContent>
        </Popover>
    )
    const variablePills = (
        <>
            {onBar.map(pill)}
            {variablesButton}
        </>
    )

    if (listed.length === 0 && !(compact && (onAdd || unset.length || lockButton))) {
        return (
            <div className="FilterBar" data-attr="dashboard-v2-filter-bar">
                {lockButton}
                {pinned.map(pill)}
                {variablePills}
                {pending && pill(pending)}
                {addMenu}
            </div>
        )
    }

    const countLabel = listed.length === 1 ? '1 filter' : `${listed.length} filters`
    const isBreakdown = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.splits
    // Headings say what each group does to the panels, since a breakdown splits them rather than narrowing them.
    const groups = [
        { title: 'Only show', items: listed.filter((filter) => !isBreakdown(filter)) },
        { title: 'Break down by', items: listed.filter(isBreakdown) },
    ].filter(({ items }) => items.length > 0)
    const withValue = listed.filter((filter) => !filter.locked || canChangeLocked)
    return (
        <div className="FilterBar" data-attr="dashboard-v2-filter-bar">
            {!compact && lockButton}
            {pinned.map(pill)}
            {variablePills}
            <Popover open={open} onOpenChange={setOpen}>
                <PopoverTrigger
                    render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filters-trigger" />}
                >
                    <IconFilter />
                    <span>
                        {compact ? (listed.length ? `Saved filters (${listed.length})` : 'Saved filters') : countLabel}
                    </span>
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="start" className="FilterBar__popover gap-0">
                    <div className="FilterBar__header">
                        <Text size="sm" render={<span />}>
                            <span className="FilterBar__title">{compact ? 'Saved filters' : 'Filters'}</span>
                            <span className="FilterBar__count"> · {listed.length} applied</span>
                        </Text>
                        {withValue.length > 0 && (
                            <Button
                                size="sm"
                                variant="link-muted"
                                onClick={() => {
                                    withValue.forEach((filter) => onValueChange(filter.id, clearedValue(filter, kinds)))
                                    setCleared((count) => count + 1)
                                }}
                                data-attr="dashboard-v2-filters-clear"
                            >
                                Clear all
                            </Button>
                        )}
                    </div>
                    {(groups.length > 0 || (compact && unset.length > 0)) && (
                        <div className="FilterBar__list">
                            {groups.map(({ title, items }) => (
                                <div key={title} className="FilterBar__group">
                                    {groups.length > 1 && <span className="FilterBar__groupTitle">{title}</span>}
                                    {items.map(pill)}
                                </div>
                            ))}
                            {compact && unset.length > 0 && (
                                <div className="FilterBar__group">
                                    {groups.length > 0 && <span className="FilterBar__groupTitle">Not applied</span>}
                                    {unset.map(pill)}
                                </div>
                            )}
                        </div>
                    )}
                    {(!compact || onAdd || lockButton) && (
                        <>
                            <Separator />
                            <div className="FilterBar__add">
                                {addMenu}
                                {compact && lockButton}
                            </div>
                        </>
                    )}
                </PopoverContent>
            </Popover>
            {pending && pill(pending)}
        </div>
    )
}
