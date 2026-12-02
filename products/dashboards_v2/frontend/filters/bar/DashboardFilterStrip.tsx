import './DashboardFilterStrip.css'

import { type ReactNode, type RefObject, useRef, useState } from 'react'

import { IconPlus, IconX } from '@posthog/icons'
import { Button, ButtonGroup, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { useViewFilters } from '../useViewFilters'
import { viewFilterIsAvailable } from '../useViewFilters'
import { FilterPill } from './FilterPill'

export function DashboardFilterStrip({
    children,
    saved,
    mine,
}: {
    children: ReactNode
    saved: SavedFilter[]
    mine: ReturnType<typeof useViewFilters>
}): JSX.Element {
    const addRef = useRef<HTMLButtonElement>(null)
    const [openedId, setOpenedId] = useState<string>()
    return (
        <section className="DashboardFilterStrip" aria-label="Filters" data-attr="dashboard-v2-filter-strip">
            {children}
            {mine.definitions.map((filter) => (
                <ButtonGroup key={filter.id} className="DashboardFilterStrip__chip">
                    <FilterPill
                        filter={filter}
                        kinds={mine.kinds}
                        value={Object.hasOwn(mine.values, filter.id) ? mine.values[filter.id].value : undefined}
                        onChange={(value) => mine.change(filter, value)}
                        defaultOpen={filter.id === openedId}
                    />
                    <Button
                        size="icon-sm"
                        variant="outline"
                        aria-label={`Remove ${filter.label ?? filter.type} from my filters`}
                        onClick={() => {
                            mine.remove(filter.id)
                            addRef.current?.focus()
                        }}
                    >
                        <IconX />
                    </Button>
                </ButtonGroup>
            ))}
            <ViewFilterPicker
                triggerRef={addRef}
                saved={saved}
                mine={mine}
                onAdd={(filter) => setOpenedId(mine.add(filter))}
            />
            {mine.definitions.length > 0 && (
                <Button
                    size="sm"
                    variant="link-muted"
                    onClick={() => {
                        mine.clear()
                        addRef.current?.focus()
                    }}
                >
                    Clear mine
                </Button>
            )}
        </section>
    )
}

function ViewFilterPicker({
    saved,
    mine,
    onAdd,
    triggerRef,
}: {
    saved: SavedFilter[]
    mine: ReturnType<typeof useViewFilters>
    onAdd: (filter: Omit<SavedFilter, 'id'>) => void
    triggerRef: RefObject<HTMLButtonElement>
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const existing = [...saved, ...mine.definitions]
    const searchKinds = mine.kinds.filter(({ Picker }) => !!Picker)
    const choose = (filter: Omit<SavedFilter, 'id'>): void => {
        if (viewFilterIsAvailable(filter, existing, mine.kinds)) {
            setOpen(false)
            onAdd(filter)
        }
    }

    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger
                render={
                    <Button
                        ref={triggerRef}
                        size="sm"
                        variant="outline"
                        aria-label="Add filter"
                        data-attr="dashboard-v2-add-view-filter"
                    />
                }
            >
                <IconPlus />
                Filter
            </PopoverTrigger>
            <PopoverContent align="start" className="DashboardFilterStrip__picker gap-0">
                <div className="DashboardFilterStrip__picker-heading">
                    <strong>Add a filter</strong>
                    <span>Only you will see this filter. It won’t be saved.</span>
                </div>
                {searchKinds.map(({ type, Picker }) =>
                    Picker ? (
                        <Picker key={type} filters={existing} onPick={choose} onClose={() => setOpen(false)} />
                    ) : null
                )}
                {searchKinds.length === 0 && (
                    <span className="DashboardFilterStrip__picker-heading">No more filters to add.</span>
                )}
            </PopoverContent>
        </Popover>
    )
}
