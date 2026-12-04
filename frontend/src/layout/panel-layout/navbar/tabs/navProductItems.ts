import { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { isFileSystemImportShown } from 'lib/utils/fileSystemImportFlags'
import { DEFINITIONS_TABS } from 'scenes/data-management/definitionsSceneTabsLogic'
import { urls } from 'scenes/urls'

import { FileSystemIconType, FileSystemImport } from '~/queries/schema/schema-general'
import { ActivityTab } from '~/types'

import { getDefaultTreeData, getDefaultTreeProducts } from '../../ProjectTree/defaultTree'
import {
    POPULAR_CATEGORY,
    POPULAR_PRODUCT_PATHS,
    ProductsItemGroup,
    groupProducts,
    productMatchesSearch,
} from './productsCatalog'

// These pages are tabs of Event definitions, so the sidebar lists only that entry for them.
const DEFINITIONS_TAB_HREFS = new Set(DEFINITIONS_TABS.filter((tab) => tab.key !== 'events').map((tab) => tab.url))

export const PEOPLE_AND_GROUPS_NAV: { label: string; iconType: FileSystemIconType } = {
    label: 'People and groups',
    iconType: 'persons',
}

export function isDefinitionsTabHref(href: string | undefined): boolean {
    return !!href && DEFINITIONS_TAB_HREFS.has(href)
}

// Items in this category sit above Starred and All products, so they are never starred or grouped.
export const PINNED_CATEGORY = 'Project'

/** Every page the Products tab can list, before feature flags apply. */
export function getNavProductPages(): FileSystemImport[] {
    return [
        {
            path: 'Home',
            category: PINNED_CATEGORY,
            iconType: 'home',
            href: urls.projectRoot(),
            visualOrder: 0,
        },
        {
            path: 'Activity',
            category: PINNED_CATEGORY,
            iconType: 'activity',
            href: urls.activity(ActivityTab.ExploreEvents),
            visualOrder: 2,
        },
        {
            path: 'Persons',
            displayLabel: PEOPLE_AND_GROUPS_NAV.label,
            category: PINNED_CATEGORY,
            iconType: PEOPLE_AND_GROUPS_NAV.iconType,
            href: urls.persons(),
            visualOrder: 3,
        },
        ...getDefaultTreeProducts().map(
            (item): FileSystemImport =>
                item.href === urls.inbox()
                    ? {
                          ...item,
                          displayLabel: 'Self-driving',
                          category: PINNED_CATEGORY,
                          visualOrder: 1,
                      }
                    : item
        ),
        ...getDefaultTreeData(),
    ]
}

export function getNavProductItems(featureFlags: FeatureFlagsSet, isOrganizationAdmin = false): FileSystemImport[] {
    const items = getNavProductPages()
    const destinations = new Map<string, FileSystemImport>()
    for (const item of items) {
        if (
            !item.href ||
            isDefinitionsTabHref(item.href) ||
            !isFileSystemImportShown(item, featureFlags, isOrganizationAdmin)
        ) {
            continue
        }
        const existing = destinations.get(item.href)
        destinations.set(item.href, existing ? { ...item, ...existing } : item)
    }
    return [...destinations.values()].map((item) =>
        POPULAR_PRODUCT_PATHS.includes(item.path) ? { ...item, category: POPULAR_CATEGORY } : item
    )
}

export function pinnedNavProducts(items: FileSystemImport[], search: string): FileSystemImport[] {
    return items
        .filter((item) => item.category === PINNED_CATEGORY && productMatchesSearch(item, search))
        .sort((a, b) => (a.visualOrder ?? Infinity) - (b.visualOrder ?? Infinity))
}

export function groupNavProducts(items: FileSystemImport[], search: string): ProductsItemGroup[] {
    return groupProducts(
        items.filter((item) => item.category !== PINNED_CATEGORY),
        search
    )
}

// Session replay opens its home page, but every recording page under /replay/ belongs to it too.
const EXTRA_MATCH_PATHS: Partial<Record<string, string[]>> = {
    'Session replay': ['/replay'],
    'Data catalog': [urls.models()],
}

function navProductMatchPaths(item: FileSystemImport): string[] {
    const hrefPath = item.href?.split(/[?#]/)[0]
    return [...(hrefPath ? [hrefPath] : []), ...(EXTRA_MATCH_PATHS[item.path] ?? [])]
}

export function navProductHrefForPath(path: string, items: FileSystemImport[]): string | null {
    let match: { href: string; matchPath: string } | null = null
    for (const item of items) {
        for (const matchPath of navProductMatchPaths(item)) {
            if (
                item.href &&
                (path === matchPath || path.startsWith(`${matchPath}/`)) &&
                (!match || matchPath.length > match.matchPath.length)
            ) {
                match = { href: item.href, matchPath }
            }
        }
    }
    return match?.href ?? null
}
