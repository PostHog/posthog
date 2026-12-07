import '../bar/AddFilterMenu.css'

import { useRef, useState } from 'react'

import {
    Button,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Popover,
    PopoverContent,
} from '@posthog/quill'

import { FilterActionMenuItems } from '../bar/FilterActionMenuItems'
import { FilterPillContent } from '../bar/FilterPillContent'
import type { FilterControlProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import type { TaxonomySearch } from '../pickers/taxonomy'
import { TaxonomyPicker } from '../pickers/TaxonomyPicker'
import {
    type BreakdownFilterConfig,
    type BreakdownFilterValue,
    type BreakdownOption,
    type BreakdownPick,
    breakdownPicks,
    MAX_BREAKDOWNS,
} from './breakdownFilterSpec'

/** Finds any other property to split by, as the property filter's "More properties" does. */
export type BreakdownSearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<BreakdownOption[]>
    /** Names a picked property the options don't list. Left out, it shows its key. */
    labelOf?: (pick: BreakdownPick) => string
    /** Each kind's id is the breakdown type its properties split by. Left out, search is a plain list. */
    taxonomy?: TaxonomySearch
}

const samePick = (a: BreakdownPick, b: BreakdownPick): boolean => a.type === b.type && a.key === b.key

export function BreakdownFilter({
    filter,
    value,
    onChange,
    defaultOpen,
    actions,
    search,
}: FilterControlProps<BreakdownFilterConfig, BreakdownFilterValue> & { search?: BreakdownSearch }): JSX.Element {
    const triggerRef = useRef<HTMLButtonElement>(null)
    const [searching, setSearching] = useState(false)
    const picks = breakdownPicks(value)
    // A property picked through search stays listed, so it can be unticked like a featured one.
    const options: BreakdownPick[] = [
        ...filter.config.options,
        ...picks.filter((pick) => !filter.config.options.some((option) => samePick(option, pick))),
    ]
    const labelOf = (pick: BreakdownPick): string =>
        filter.config.options.find((option) => samePick(option, pick))?.label ?? search?.labelOf?.(pick) ?? pick.key
    const full = picks.length >= MAX_BREAKDOWNS
    const namespace = search?.taxonomy?.namespace?.() ?? 'default'
    const toggle = (pick: BreakdownPick, checked: boolean): void => {
        const next = checked ? [...picks, pick] : picks.filter((other) => !samePick(other, pick))
        onChange(next.length > 0 ? next : undefined)
    }
    const add = (pick: BreakdownPick): void => {
        setSearching(false)
        if (!picks.some((other) => samePick(other, pick)) && !full) {
            onChange([...picks, pick])
        }
    }
    return (
        <>
            <DropdownMenu defaultOpen={defaultOpen}>
                <DropdownMenuTrigger
                    render={
                        <Button
                            ref={triggerRef}
                            size="sm"
                            variant="outline"
                            data-attr="dashboard-v2-filter-breakdown"
                        />
                    }
                >
                    <FilterPillContent
                        label={filter.label ?? 'Breakdown'}
                        summary={picks.length > 0 ? picks.map(labelOf).join(', ') : undefined}
                    />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start">
                    <DropdownMenuGroup>
                        <DropdownMenuLabel>Suggested</DropdownMenuLabel>
                        {options.map((option) => {
                            const checked = picks.some((pick) => samePick(pick, option))
                            return (
                                <DropdownMenuCheckboxItem
                                    key={`${option.type}:${option.key}`}
                                    checked={checked}
                                    disabled={!checked && full}
                                    closeOnClick={false}
                                    onCheckedChange={(next) => toggle({ type: option.type, key: option.key }, next)}
                                >
                                    {labelOf(option)}
                                </DropdownMenuCheckboxItem>
                            )
                        })}
                    </DropdownMenuGroup>
                    {search && (
                        <>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                                disabled={full}
                                data-attr="dashboard-v2-breakdown-search"
                                onClick={() => setSearching(true)}
                            >
                                {search.label}
                            </DropdownMenuItem>
                        </>
                    )}
                    <FilterActionMenuItems actions={actions} />
                </DropdownMenuContent>
            </DropdownMenu>
            {search && (
                <Popover open={searching} onOpenChange={setSearching}>
                    <PopoverContent anchor={triggerRef} align="start" className="AddFilterMenu__popover">
                        {search.taxonomy ? (
                            <TaxonomyPicker
                                kinds={search.taxonomy.kinds}
                                variant={search.taxonomy.variant?.()}
                                loadValues={search.taxonomy.values}
                                namespace={namespace}
                                recentStorageKey={`dashboards-v2-recent-properties-${namespace}`}
                                placeholder="Search properties"
                                onPick={({ kind, item }) => add({ type: kind, key: item.key })}
                            />
                        ) : (
                            <FieldSearch
                                load={search.load}
                                placeholder="Search properties"
                                onPick={({ type, key }) => add({ type, key })}
                            />
                        )}
                    </PopoverContent>
                </Popover>
            )}
        </>
    )
}
