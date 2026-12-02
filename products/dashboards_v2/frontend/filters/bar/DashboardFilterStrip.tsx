import './DashboardFilterStrip.css'

import { type ReactNode, type RefObject, useId, useRef, useState } from 'react'

import { IconFilter, IconPlus, IconX } from '@posthog/icons'
import { Button, ButtonGroup, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { useViewFilters } from '../useViewFilters'
import { viewFilterIsAvailable } from '../useViewFilters'
import { FilterPill } from './FilterPill'

export function DashboardFilterStrip({
    children,
    saved,
    mine,
    canAddSaved,
}: {
    children: ReactNode
    saved: SavedFilter[]
    mine: ReturnType<typeof useViewFilters>
    canAddSaved: boolean
}): JSX.Element {
    const headingId = useId()
    const addRef = useRef<HTMLButtonElement>(null)
    const [openedId, setOpenedId] = useState<string>()
    const applied = mine.applied.length
    const hasShared = saved.length > 0 || canAddSaved
    return (
        <section className="DashboardFilterStrip" aria-labelledby={headingId} data-attr="dashboard-v2-filter-strip">
            {hasShared && (
                <div className="DashboardFilterStrip__row" role="group" aria-label="Dashboard filters">
                    <div className="DashboardFilterStrip__intro">
                        <span className="DashboardFilterStrip__label">Dashboard filters</span>
                        <span className="DashboardFilterStrip__hint">Available to everyone</span>
                    </div>
                    <div className="DashboardFilterStrip__controls">{children}</div>
                </div>
            )}
            <div className="DashboardFilterStrip__row DashboardFilterStrip__row--personal">
                <div className="DashboardFilterStrip__intro">
                    <span className="DashboardFilterStrip__label" id={headingId}>
                        <IconFilter aria-hidden />
                        My filters
                        <span className="DashboardFilterStrip__count" aria-live="polite">
                            {applied > 0 ? <span aria-label={`${applied} active`}>{applied}</span> : null}
                        </span>
                    </span>
                    <span className="DashboardFilterStrip__hint">Only in this view</span>
                </div>
                <div className="DashboardFilterStrip__controls">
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
                </div>
            </div>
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
    const quickPicks = mine.kinds
        .flatMap(({ addFilterOptions }) => addFilterOptions.map(({ create }) => create()))
        .filter((filter) => viewFilterIsAvailable(filter, existing, mine.kinds))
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
                    <Button ref={triggerRef} size="sm" variant="outline" data-attr="dashboard-v2-add-view-filter" />
                }
            >
                <IconPlus />
                Add filter
            </PopoverTrigger>
            <PopoverContent align="start" className="DashboardFilterStrip__picker gap-0">
                <div className="DashboardFilterStrip__picker-heading">
                    <strong>Add a filter</strong>
                    <span>Only you will see this filter. It won’t be saved.</span>
                </div>
                {quickPicks.length > 0 && (
                    <div className="DashboardFilterStrip__quick" role="group" aria-label="Common properties">
                        {quickPicks.map((filter) => (
                            <Button
                                key={`${filter.type}:${filter.label}`}
                                size="sm"
                                variant="outline"
                                onClick={() => choose(filter)}
                            >
                                {filter.label ?? filter.type}
                            </Button>
                        ))}
                    </div>
                )}
                {searchKinds.map(({ type, Picker }) =>
                    Picker ? (
                        <Picker key={type} filters={existing} onPick={choose} onClose={() => setOpen(false)} />
                    ) : null
                )}
                {quickPicks.length === 0 && searchKinds.length === 0 && (
                    <span className="DashboardFilterStrip__picker-heading">No more filters to add.</span>
                )}
            </PopoverContent>
        </Popover>
    )
}
