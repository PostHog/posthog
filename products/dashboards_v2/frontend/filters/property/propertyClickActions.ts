import { PropertyOperator } from '~/types'

import type { MenuAction } from '../../menu/menuAction'
import type { FilterControls } from '../filtersContext'
import { PROPERTY_FILTER_TYPE, type PropertyFilterConfig, type PropertyFilterValue } from './propertyFilterSpec'

// PostHog's stand-in for a missing breakdown value, which no property filter can match.
const BREAKDOWN_PLACEHOLDER_PREFIX = '$$_posthog_breakdown_'

export function propertyClickAction(
    mode: 'filter-to' | 'exclude',
    labels: Record<string, string> | undefined,
    { filters, saved }: FilterControls
): MenuAction | null {
    const key = labels?.breakdown
    const value = labels?.breakdown_value
    if (!key || value === undefined || value.startsWith(BREAKDOWN_PLACEHOLDER_PREFIX) || !filters) {
        return null
    }
    // Frames from older results carry no `breakdown_type`, so those match on the property name alone.
    const source = labels?.breakdown_type
    const filter = saved?.find((candidate) => {
        const config = candidate.config as PropertyFilterConfig
        return candidate.type === PROPERTY_FILTER_TYPE && config.key === key && (!source || config.source === source)
    })
    const current = filter ? ((filters.values[filter.id] as PropertyFilterValue | undefined) ?? []) : []
    const next: PropertyFilterValue =
        mode === 'filter-to'
            ? [{ operator: PropertyOperator.Exact, value: [value] }]
            : [...current, { operator: PropertyOperator.IsNot, value: [value] }]
    return {
        key: mode,
        label: mode === 'filter-to' ? `Filter to ${value}` : `Exclude ${value}`,
        dataAttr: `dashboard-v2-chart-click-${mode}`,
        disabledReason: filter ? null : `Add a ${key} filter to this dashboard first`,
        onSelect: () => filter && filters.onValueChange(filter.id, next),
    }
}
