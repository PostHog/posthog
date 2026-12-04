import './PanelFilters.css'

import { type ReactNode, useState } from 'react'

import { IconChevronDown, IconFilter } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

/**
 * A panel's own filters behind one button, as the dashboard's filter bar collapses its list. The panel draws its
 * controls as children; this adds the trigger, the applied count and "Clear all".
 */
export function PanelFiltersPopover({
    applied,
    onClear,
    children,
}: {
    /** How many of the panel's filters are set. */
    applied: number
    /** Given, "Clear all" shows while a filter is set. Left out, the person can't change them. */
    onClear?: () => void
    children: ReactNode
}): JSX.Element | null {
    const [open, setOpen] = useState(false)
    if (!onClear && applied === 0) {
        return null
    }
    let label = 'Filters'
    if (applied > 0) {
        label = applied === 1 ? '1 filter' : `${applied} filters`
    }
    return (
        <div className="PanelFilters">
            <Popover open={open} onOpenChange={setOpen}>
                <PopoverTrigger render={<Button size="sm" variant="outline" data-attr="dashboard-v2-panel-filters" />}>
                    <IconFilter />
                    <span>{label}</span>
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="start" className="PanelFilters__popover">
                    {children}
                    {applied > 0 && onClear && (
                        <Button
                            size="sm"
                            variant="link-muted"
                            onClick={onClear}
                            data-attr="dashboard-v2-panel-filters-clear"
                        >
                            Clear all
                        </Button>
                    )}
                </PopoverContent>
            </Popover>
        </div>
    )
}
