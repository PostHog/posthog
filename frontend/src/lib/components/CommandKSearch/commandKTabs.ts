import { SearchItem } from 'lib/components/Search/searchItems'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'

import { TODAY_PANES } from '~/layout/today/todayRailItems'
import { TodayRailPane, railPaneForPath } from '~/layout/today/todayShellLogic'

import type { CommandKRow, CommandKSection, LocalLists } from './commandKSections'
import { isSelectable } from './commandKSections'

export const ALL_TAB = 'all'
export type CommandKTab = typeof ALL_TAB | TodayRailPane

/** Starred items the All tab shows before its Load more row, and how many each press adds. */
export const STARRED_PAGE_SIZE = 5

/** Item categories whose rows show the rail pane they belong to, so people learn where a product lives. */
const BUCKETED_CATEGORIES = new Set(['tools', 'tabs', 'data-management', 'people', 'health'])

/** Sections that belong to the query rather than to any pane, so every tab keeps them. */
const TAB_AGNOSTIC_SECTIONS = new Set(['filters', 'suggestions', 'notice', 'loading-more', 'ask-ai'])

/**
 * The tabs under the input: All, then the panes the person's rail shows in their order, then Products and Settings,
 * which the rail pins apart from the others. Without the new navigation there is no rail, so only All.
 */
export function commandKTabs(railEnabled: boolean, shownRailPanes: TodayRailPane[]): CommandKTab[] {
    if (!railEnabled) {
        return [ALL_TAB]
    }
    const panes = shownRailPanes.filter((pane) => pane !== 'products' && pane !== 'settings')
    return [ALL_TAB, ...panes, 'products', 'settings']
}

export const tabLabel = (tab: CommandKTab): string => (tab === ALL_TAB ? 'All' : TODAY_PANES[tab].label)

const SIDEBAR_ITEM_PREFIX = 'sidebar-'

/** The id of the row that opens a pane's sidebar. `itemPane` reads the pane back from it. */
export const sidebarItemId = (pane: TodayRailPane): string => `${SIDEBAR_ITEM_PREFIX}${pane}`

const paneCache = new WeakMap<FeatureFlagsSet, Map<string, TodayRailPane | null>>()

/** The pane a path belongs to. Memoized per flag set, because the route matcher walks every product on each call. */
function paneForHref(href: string, featureFlags: FeatureFlagsSet): TodayRailPane | null {
    let byHref = paneCache.get(featureFlags)
    if (!byHref) {
        byHref = new Map()
        paneCache.set(featureFlags, byHref)
    }
    if (!byHref.has(href)) {
        byHref.set(href, railPaneForPath(href.split(/[?#]/)[0], featureFlags))
    }
    return byHref.get(href) ?? null
}

/**
 * The rail pane an item belongs to, matched the way the rail matches the page it opens. Items with no page, such as
 * Log out, belong to no pane and show only under All.
 */
export function itemPane(item: SearchItem, featureFlags: FeatureFlagsSet): TodayRailPane | null {
    if (item.category === 'sidebar' && item.id.startsWith(SIDEBAR_ITEM_PREFIX)) {
        return item.id.slice(SIDEBAR_ITEM_PREFIX.length) as TodayRailPane
    }
    if (item.category === 'settings' || item.itemType === 'settings') {
        return 'settings'
    }
    return item.href ? paneForHref(item.href, featureFlags) : null
}

/** The pane a row's item belongs to, or null for a row that is not an item. */
const rowPane = (row: CommandKRow, featureFlags: FeatureFlagsSet): TodayRailPane | null =>
    row.kind === 'item' ? itemPane(row.item, featureFlags) : null

/** How many distinct items each pane holds across the sections, for the counts on the tabs. */
export function tabCounts(
    sections: CommandKSection[],
    featureFlags: FeatureFlagsSet
): Partial<Record<CommandKTab, number>> {
    const seen = new Set<string>()
    const counts: Partial<Record<CommandKTab, number>> = {}
    for (const section of sections) {
        for (const row of section.rows) {
            if (row.kind !== 'item' || seen.has(row.item.id)) {
                continue
            }
            seen.add(row.item.id)
            counts[ALL_TAB] = (counts[ALL_TAB] ?? 0) + 1
            const pane = rowPane(row, featureFlags)
            if (pane) {
                counts[pane] = (counts[pane] ?? 0) + 1
            }
        }
    }
    return counts
}

/** Adds the pane each product row belongs to, which the All tab shows at the end of the row. */
function withBuckets(sections: CommandKSection[], featureFlags: FeatureFlagsSet): CommandKSection[] {
    return sections.map((section) => ({
        ...section,
        rows: section.rows.map((row) => {
            if (row.kind !== 'item' || !BUCKETED_CATEGORIES.has(row.item.category)) {
                return row
            }
            const pane = itemPane(row.item, featureFlags)
            return pane ? { ...row, bucket: pane } : row
        }),
    }))
}

/** Limits All's Starred section to `limit` items, ending it with a Load more row while more remain. */
function withStarredLimit(sections: CommandKSection[], limit: number): CommandKSection[] {
    return sections.map((section) => {
        if (section.key !== 'starred') {
            return section
        }
        const remaining = section.rows.length - limit
        if (remaining <= 0) {
            return { ...section, count: section.rows.length }
        }
        return {
            ...section,
            count: section.rows.length,
            rows: [
                ...section.rows.slice(0, limit),
                {
                    kind: 'expand',
                    key: 'starred/load-more',
                    group: 'starred',
                    label: `Load ${Math.min(remaining, STARRED_PAGE_SIZE)} more`,
                },
            ],
        }
    })
}

/** Keeps the rows of one pane. A section left with no items drops out, unless it is still loading. */
function sectionsForPane(
    sections: CommandKSection[],
    pane: TodayRailPane,
    featureFlags: FeatureFlagsSet
): CommandKSection[] {
    return sections.flatMap((section) => {
        if (TAB_AGNOSTIC_SECTIONS.has(section.key)) {
            return [section]
        }
        const kept = section.rows.filter((row) => row.kind !== 'item' || rowPane(row, featureFlags) === pane)
        const items = kept.filter((row) => row.kind === 'item').length
        if (items === 0) {
            return section.state === 'loading' ? [section] : []
        }
        // See all and Show all rows count every item of their group, so they leave once the tab hides any of them.
        const dropped = section.rows.length !== kept.length
        const rows = dropped ? kept.filter((row) => row.kind !== 'scope' && row.kind !== 'expand') : kept
        return [{ ...section, rows, count: section.count !== undefined && dropped ? items : section.count }]
    })
}

/**
 * The empty palette of a pane tab: a row that opens the pane's sidebar, then its recents, starred items, products,
 * and the pages of the lists that hold no products, such as Data management or the settings levels.
 */
function emptySectionsForPane(
    local: LocalLists,
    pane: TodayRailPane,
    featureFlags: FeatureFlagsSet
): CommandKSection[] {
    const inPane = (item: SearchItem): boolean => itemPane(item, featureFlags) === pane
    const hrefs = new Set<string>()
    const unique = (items: SearchItem[]): SearchItem[] =>
        items.filter((item) => {
            if (!item.href) {
                return true
            }
            if (hrefs.has(item.href)) {
                return false
            }
            hrefs.add(item.href)
            return true
        })
    const section = (key: CommandKSection['key'], label: string, items: SearchItem[]): CommandKSection => ({
        key,
        label,
        state: 'ready',
        rows: items.map((item) => ({ kind: 'item', key: `${key}/${item.id}`, item, section: key })),
    })
    const products = unique(local.products.filter((item) => !item.parentName && inPane(item)))
    const pages = unique(
        [...local['data-management'], ...local.people, ...local.health].filter(
            (item) => !item.parentName && inPane(item)
        )
    )
    // Settings would list every single setting, so the tab offers the levels and sections, not each setting.
    const settings = pane === 'settings' ? local.settings.filter((item) => !item.href?.includes('#')) : []
    return [
        section('sidebar', 'Sidebar', local.sidebar.filter(inPane)),
        section('recents', 'Recents', local.recents.filter(inPane)),
        section('starred', 'Starred', local.starred.filter(inPane)),
        section('products', 'Products', products),
        section('pages', 'Pages', pages),
        section('settings', 'Settings', settings),
    ].filter((built) => built.rows.length > 0)
}

export interface TabSectionsInput {
    sections: CommandKSection[]
    tab: CommandKTab
    emptyMode: boolean
    local: LocalLists
    featureFlags: FeatureFlagsSet
    starredLimit: number
    railEnabled: boolean
}

/** The sections the active tab shows, built from the sections of the whole query. */
export function tabSections({
    sections,
    tab,
    emptyMode,
    local,
    featureFlags,
    starredLimit,
    railEnabled,
}: TabSectionsInput): CommandKSection[] {
    if (tab === ALL_TAB) {
        const limited = emptyMode ? withStarredLimit(sections, starredLimit) : sections
        return railEnabled ? withBuckets(limited, featureFlags) : limited
    }
    const built = emptyMode
        ? emptySectionsForPane(local, tab, featureFlags)
        : sectionsForPane(sections, tab, featureFlags)
    if (!built.some((section) => section.rows.some(isSelectable)) && !built.some((s) => s.state === 'loading')) {
        return [
            ...built,
            {
                key: 'tab-empty',
                label: '',
                state: 'ready',
                rows: [
                    {
                        kind: 'message',
                        key: 'tab-empty/message',
                        text: emptyMode
                            ? `Nothing in ${tabLabel(tab)} yet`
                            : `No matches in ${tabLabel(tab)}. Press ← or → to check other tabs.`,
                    },
                ],
            },
        ]
    }
    return built
}

/** The tab `direction` steps away, wrapping at either end like a tab list. */
export function adjacentTab(tabs: CommandKTab[], current: CommandKTab, direction: 1 | -1): CommandKTab {
    const index = Math.max(0, tabs.indexOf(current))
    return tabs[(index + direction + tabs.length) % tabs.length]
}
