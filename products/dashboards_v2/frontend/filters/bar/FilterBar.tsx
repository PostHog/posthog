import './FilterBar.css'

import { useLayoutEffect, useRef, useState } from 'react'

import { IconChevronDown, IconFilter, IconLock, IconPlus } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Separator, Text } from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { FilterDefinition } from '../filterDefinition'
import { activeFirst, clearedValue, filterValue } from '../filtersContext'
import { findFilterKind } from '../filterSpec'
import { type FilterPreset, isPresetFilter } from '../presets/filterPresets'
import { AddFilterMenu } from './AddFilterMenu'
import { FilterPill } from './FilterPill'
import { FilterPresetMenu } from './FilterPresetMenu'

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
    /** Named sets of values a viewer applies in one pick. Left out, the bar has no presets menu. */
    presets?: FilterPreset[]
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
    presets,
}: FilterBarProps): JSX.Element | null {
    const [open, setOpen] = useState(false)
    const [variablesOpen, setVariablesOpen] = useState(false)
    // A filter this bar just added stays on the bar with its picker open until it has a value. Undo or redo bringing
    // a filter back does not count as added here.
    const [pendingId, setPendingId] = useState<string | null>(null)
    // A row pill renders before the bar learns it was just added, so it remounts once to open. The key keeps the
    // suffix afterwards, so picking a value doesn't remount and close the menu mid-choice.
    const [openedId, setOpenedId] = useState<string | null>(null)
    const addedHere = useRef(false)
    // A value picked along with a new filter waits here until the host gives the filter its id.
    const addedValue = useRef<unknown>(undefined)
    const valueChange = useRef(onValueChange)
    valueChange.current = onValueChange
    // oxlint-disable-next-line react-doctor/rerender-lazy-ref-init
    const knownIds = useRef(new Set(filters.map((filter) => filter.id)))
    useLayoutEffect(() => {
        if (addedHere.current) {
            const added = filters.find((filter) => !knownIds.current.has(filter.id))
            if (added && addedValue.current !== undefined) {
                valueChange.current(added.id, addedValue.current)
            } else if (added) {
                setPendingId(added.id)
                setOpenedId(added.id)
            }
        }
        knownIds.current = new Set(filters.map((filter) => filter.id))
        addedHere.current = false
        addedValue.current = undefined
    }, [filters])

    const pendingHasValue = pendingId !== null && filterValue(values, pendingId) !== undefined
    useLayoutEffect(() => {
        if (pendingHasValue) {
            setPendingId(null)
        }
    }, [pendingHasValue])
    // Clear all remounts the pills, so an editor holding drafts of the cleared value starts again from nothing.
    const [cleared, setCleared] = useState(0)

    const isSplit = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.splits
    // A breakdown changes a chart's shape rather than narrowing it, so it sits in the row with the time range.
    const isRowed = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.pinned || isSplit(filter)
    const pinned = filters.filter(isRowed)
    const splitOptions = onAdd
        ? kinds
              .filter((kind) => kind.splits && !filters.some((filter) => filter.type === kind.type))
              .flatMap((kind) => kind.addFilterOptions)
        : []
    const isInput = (filter: SavedFilter): boolean => !!findFilterKind(kinds, filter.type)?.input
    const isOnBar = (filter: SavedFilter): boolean => (filter.placement ?? (isInput(filter) ? 'bar' : 'menu')) === 'bar'
    const variables = filters.filter(isInput)
    const onBar = filters.filter((filter) => !isRowed(filter) && isOnBar(filter))
    const offBar = variables.filter((filter) => !isOnBar(filter))
    const pills = filters.filter((filter) => !isRowed(filter) && !isInput(filter) && !isOnBar(filter))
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
            key={`${filter.id}-${cleared}${isRowed(filter) && filter.id === openedId ? '-opened' : ''}`}
            filter={filter}
            kinds={kinds}
            value={filterValue(values, filter.id)}
            onChange={(value) => onValueChange(filter.id, value)}
            // A pinned filter, such as the time range, always shows, so it has nothing to remove.
            onRemove={
                onRemove && !isPresetFilter(filter.id) && (isSplit(filter) || !isRowed(filter))
                    ? () => onRemove(filter.id)
                    : undefined
            }
            placement={
                onPlace && !isRowed(filter) && !isPresetFilter(filter.id)
                    ? { pinned: isOnBar(filter), onChange: (next) => onPlace(filter.id, next ? 'bar' : 'menu') }
                    : undefined
            }
            onUpdate={onUpdate && !isPresetFilter(filter.id) ? (change) => onUpdate(filter.id, change) : undefined}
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
            // A preset's filter isn't on the board, so an editor can still add one on its field.
            filters={filters.filter((filter) => !isPresetFilter(filter.id))}
            kinds={kinds}
            onAdd={
                onAdd &&
                ((filter, value) => {
                    addedHere.current = true
                    addedValue.current = value
                    setOpen(false)
                    onAdd(filter)
                })
            }
            suggested={{
                filters: unset,
                onPick: (id) => {
                    setOpen(false)
                    setPendingId(id)
                },
            }}
            onPickExisting={(id, value) => {
                setOpen(false)
                const existing = filters.find((filter) => filter.id === id)
                if (value === undefined || (existing?.locked && !canChangeLocked)) {
                    setPendingId(id)
                } else {
                    onValueChange(id, value)
                }
            }}
        />
    )

    const presetMenu = presets && presets.length > 0 && (
        <FilterPresetMenu
            presets={presets}
            filters={filters}
            kinds={kinds}
            values={values}
            onValueChange={onValueChange}
            canChangeLocked={canChangeLocked}
        />
    )
    const splitButtons = splitOptions.map((option) => (
        <Button
            key={option.label}
            size="sm"
            variant="outline"
            data-attr="dashboard-v2-add-breakdown"
            onClick={() => {
                addedHere.current = true
                onAdd?.(option.create())
            }}
        >
            <IconPlus />
            <span>{option.label}</span>
        </Button>
    ))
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

    if (listed.length === 0) {
        return (
            <div className="FilterBar" data-attr="dashboard-v2-filter-bar">
                {lockButton}
                {pinned.map(pill)}
                {splitButtons}
                {variablePills}
                {pending && pill(pending)}
                {addMenu}
                {presetMenu}
            </div>
        )
    }

    const countLabel = listed.length === 1 ? '1 filter' : `${listed.length} filters`
    const withValue = listed.filter((filter) => !filter.locked || canChangeLocked)
    return (
        <div className="FilterBar" data-attr="dashboard-v2-filter-bar">
            {lockButton}
            {pinned.map(pill)}
            {splitButtons}
            {variablePills}
            <Popover open={open} onOpenChange={setOpen}>
                <PopoverTrigger
                    render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filters-trigger" />}
                >
                    <IconFilter />
                    <span>{countLabel}</span>
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="start" className="FilterBar__popover gap-0">
                    <div className="FilterBar__header">
                        <Text size="sm" render={<span />}>
                            <span className="FilterBar__title">Filters</span>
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
                    <div className="FilterBar__list">{listed.map(pill)}</div>
                    <Separator />
                    <div className="FilterBar__add">{addMenu}</div>
                </PopoverContent>
            </Popover>
            {pending && pill(pending)}
            {presetMenu}
        </div>
    )
}
