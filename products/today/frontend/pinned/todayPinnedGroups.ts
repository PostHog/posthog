import { fileSystemBaseType, isAnalyticsType } from 'scenes/analytics/analyticsUtils'

import type { TodayRailPane } from '~/layout/today/todayShellLogic'

import type { HomeObjectRow } from '../home/todayHomeObjects'
import { railEntryMatchesPane } from '../rail/todayRailPreviewItems'

export type TodayPinnedGroupKey = TodayRailPane | 'other'

export interface TodayPinnedGroup {
    key: TodayPinnedGroupKey
    rows: HomeObjectRow[]
}

/** The first of `panes` that lists pins of this type, or null when none of them does. */
export function pinnedRowPane(type: string, panes: TodayRailPane[]): TodayRailPane | null {
    // The Analytics pane picks its pins with `isAnalyticsType`, so it has no type list for `railEntryMatchesPane`.
    if (panes.includes('analytics') && isAnalyticsType(fileSystemBaseType(type))) {
        return 'analytics'
    }
    return (
        panes.find((pane) => pane !== 'pinned' && pane !== 'products' && railEntryMatchesPane({ type }, pane)) ?? null
    )
}

/**
 * The pins grouped by the pane that lists them. Starred products come first, then the panes in the order of `panes`,
 * which is the person's rail order. A pin that no pane lists, for example one whose pane a flag turns off, goes to the
 * last group. Each group keeps the pin order.
 */
export function pinnedGroups(
    rows: HomeObjectRow[],
    panes: TodayRailPane[],
    starredProductHrefs: Set<string>
): TodayPinnedGroup[] {
    const rowsByKey = new Map<TodayPinnedGroupKey, HomeObjectRow[]>()
    for (const row of rows) {
        const key = starredProductHrefs.has(row.href) ? 'products' : (pinnedRowPane(row.type, panes) ?? 'other')
        rowsByKey.set(key, [...(rowsByKey.get(key) ?? []), row])
    }
    const keys: TodayPinnedGroupKey[] = ['products', ...panes.filter((pane) => pane !== 'products'), 'other']
    return keys.flatMap((key) => {
        const groupRows = rowsByKey.get(key)
        return groupRows ? [{ key, rows: groupRows }] : []
    })
}
