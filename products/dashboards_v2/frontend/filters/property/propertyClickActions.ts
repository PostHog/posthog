import { PropertyOperator } from '~/types'

import type { MenuAction } from '../../menu/menuAction'
import { type FilterControls, filterValue } from '../filtersContext'
import { PROPERTY_FILTER_TYPE, type PropertyFilterConfig, type PropertyFilterValue } from './propertyFilterSpec'

// PostHog's stand-in for a missing breakdown value, which no property filter can match.
const BREAKDOWN_PLACEHOLDER_PREFIX = '$$_posthog_breakdown_'
const HISTOGRAM_BUCKET = /^\[-?[\d.e+-]+,\s*-?[\d.e+-]+\]$/

export function propertyClickAction(
    mode: 'filter-to' | 'exclude',
    labels: Record<string, string> | undefined,
    { filters, saved, canChangeLocked }: FilterControls
): MenuAction | null {
    const key = labels?.breakdown
    const value = labels?.breakdown_value
    // A histogram bucket such as `[10,17.5]` is a range, which an exact property match would never find.
    const isBucket = HISTOGRAM_BUCKET.test(value ?? '')
    if (!key || value === undefined || isBucket || value.startsWith(BREAKDOWN_PLACEHOLDER_PREFIX) || !filters) {
        return null
    }
    // Frames from older results carry no `breakdown_type`, so those match on the property name alone.
    const source = labels?.breakdown_type
    const filter = saved?.find((candidate) => {
        const config = candidate.config as PropertyFilterConfig
        return candidate.type === PROPERTY_FILTER_TYPE && config.key === key && (!source || config.source === source)
    })
    const current = filter ? ((filterValue(filters.values, filter.id) as PropertyFilterValue | undefined) ?? []) : []
    const next: PropertyFilterValue =
        mode === 'filter-to'
            ? [{ operator: PropertyOperator.Exact, value: [value] }]
            : [...current, { operator: PropertyOperator.IsNot, value: [value] }]
    return {
        key: mode,
        label: mode === 'filter-to' ? `Filter to ${value}` : `Exclude ${value}`,
        dataAttr: `dashboard-v2-chart-click-${mode}`,
        disabledReason: !filter
            ? `Add a ${key} filter to this dashboard first`
            : filter.locked && !canChangeLocked
              ? 'An editor locked this filter'
              : null,
        onSelect: () => filter && filters.onValueChange(filter.id, next),
    }
}
