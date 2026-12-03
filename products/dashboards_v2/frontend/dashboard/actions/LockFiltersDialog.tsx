import './LockFiltersDialog.css'

import {
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogHeader,
    DialogTitle,
    Label,
    Switch,
} from '@posthog/quill'

import { filterValue, withDefaultValues } from '../../filters/filtersContext'
import { findFilterKind } from '../../filters/filterSpec'
import { TIME_FILTER_TYPE, defaultTime } from '../../filters/time/timeFilterSpec'
import { useDashboard } from '../core/dashboardContext'

/** Where an editor locks filters to their current value for viewers, away from the filter bar viewers use. */
export function LockFiltersDialog(): JSX.Element {
    const { dashboard, filters, onEdit, lockingFilters, showLockFilters } = useDashboard()
    const saved = dashboard.filters ?? []
    // Defaults count as values, so a variable or time range nobody has changed can still be locked as it shows.
    const values = filters ? withDefaultValues(filters.values, saved, filters.kinds) : {}
    const fallback = (filter: (typeof saved)[number]): unknown =>
        filter.type === TIME_FILTER_TYPE ? defaultTime(saved) : undefined
    // Only a filter with a value can be locked, so the others aren't listed.
    const lockable = saved
        .map((filter) => ({
            filter,
            value: filterValue(values, filter.id) ?? filter.value ?? fallback(filter),
        }))
        .filter(({ filter, value }) => filter.locked || value !== undefined)
    const isInput = (filter: (typeof saved)[number]): boolean =>
        !!filters && !!findFilterKind(filters.kinds, filter.type)?.input
    const groups = [
        { title: 'Variables', items: lockable.filter(({ filter }) => isInput(filter)) },
        { title: 'Filters', items: lockable.filter(({ filter }) => !isInput(filter)) },
    ].filter(({ items }) => items.length > 0)
    return (
        <Dialog open={lockingFilters} onOpenChange={showLockFilters}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Lock filters</DialogTitle>
                    <DialogDescription>
                        People with read-only access see the dashboard with these filter values and can't change them.
                    </DialogDescription>
                </DialogHeader>
                <DialogBody>
                    <div className="LockFiltersDialog__list">
                        {lockable.length === 0 && (
                            <span className="LockFiltersDialog__hint">Set a filter's value first.</span>
                        )}
                        {groups.map(({ title, items }) => (
                            <div key={title} className="LockFiltersDialog__group">
                                <span className="LockFiltersDialog__groupTitle">{title}</span>
                                {items.map(({ filter, value }) => {
                                    const id = `lock-filter-${filter.id}`
                                    return (
                                        <div key={filter.id} className="LockFiltersDialog__row">
                                            <Label htmlFor={id}>{filter.label ?? filter.type}</Label>
                                            <Switch
                                                id={id}
                                                checked={!!filter.locked}
                                                data-attr="dashboard-v2-lock-filter"
                                                onCheckedChange={(checked) =>
                                                    onEdit({
                                                        edit: 'setFilterLocked',
                                                        id: filter.id,
                                                        ...(checked ? { value } : {}),
                                                    })
                                                }
                                            />
                                        </div>
                                    )
                                })}
                            </div>
                        ))}
                    </div>
                </DialogBody>
            </DialogContent>
        </Dialog>
    )
}
