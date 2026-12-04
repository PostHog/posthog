import { IconBuilding, IconPeople, IconPerson, IconSupport } from '@posthog/icons'

import { fileSystemBaseType } from 'scenes/analytics/analyticsUtils'
import { libraryObjectHref, libraryObjectName } from 'scenes/library/libraryUtils'

import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { escapePath } from '~/layout/panel-layout/ProjectTree/utils'
import { unpinnedRecents } from '~/layout/today/sidebar/hrefPins'
import { newestByName } from '~/layout/today/todayNewestByName'
import { TODAY_PEOPLE_RECENT_TYPES } from '~/layout/today/todayPeople'
import { TODAY_PRODUCT_PANES } from '~/layout/today/todayProductPanes'
import type { StoredReleaseRecent } from '~/layout/today/todayRecents'
import { todayRecordType } from '~/layout/today/todayRecordTypes'
import { namedReleaseEntries, releasePinEntries } from '~/layout/today/todayReleasePins'
import { TodayRailPane } from '~/layout/today/todayShellLogic'
import { FileSystemEntry, FileSystemIconType } from '~/queries/schema/schema-general'

import type { TodayRailPreviewItem } from './TodayRailPreviewList'

export const RAIL_RECENTS_LIMIT = 3

const PEOPLE_ICONS: Record<string, JSX.Element> = {
    person: <IconPerson />,
    group: <IconBuilding />,
    account: <IconBuilding />,
    cohort: <IconPeople />,
    ticket: <IconSupport />,
}

const PANE_TYPES: Partial<Record<TodayRailPane, readonly string[]>> = {
    people: TODAY_PEOPLE_RECENT_TYPES,
    release: ['feature_flag', 'experiment', 'early_access_feature', 'release'],
    ...Object.fromEntries(TODAY_PRODUCT_PANES.map((config) => [config.pane, config.recentTypes])),
}

export function railEntryMatchesPane(entry: FileSystemEntry, pane: TodayRailPane): boolean {
    const type = fileSystemBaseType(entry.type)
    if (pane === 'products') {
        return !['folder', 'task'].includes(type)
    }
    // A pane lists most types by their base, such as `insight`, but some by their full type, such as `hog_function/destination`.
    const paneTypes = PANE_TYPES[pane] ?? []
    return paneTypes.includes(type) || paneTypes.includes(entry.type ?? '')
}

export function railPreviewItem(entry: FileSystemEntry): TodayRailPreviewItem | null {
    const href = libraryObjectHref(entry)
    if (!href) {
        return null
    }
    return {
        name: libraryObjectName(entry),
        href,
        // The icon the pane's sidebar gives the type, such as the inbox for a scout, so a row looks the same in both.
        icon:
            PEOPLE_ICONS[entry.type ?? ''] ??
            iconForType(todayRecordType(entry.type ?? '').iconType ?? (entry.type as FileSystemIconType)),
    }
}

export function railPreviewItems(entries: FileSystemEntry[], pane: TodayRailPane): TodayRailPreviewItem[] {
    return [
        ...new Map(
            entries
                .filter((entry) => railEntryMatchesPane(entry, pane))
                .flatMap((entry) => {
                    const item = railPreviewItem(entry)
                    return item ? [[item.href, item] as const] : []
                })
        ).values(),
    ]
}

export function railRecentItems(items: TodayRailPreviewItem[], pins: TodayRailPreviewItem[]): TodayRailPreviewItem[] {
    const unique = [...new Map(items.map((item) => [item.href, item])).values()]
    return newestByName(
        unpinnedRecents(unique, pins),
        (item) => item.name,
        (item) => item.href,
        RAIL_RECENTS_LIMIT
    )
}

export function localRecentEntry(recent: { type: string; name: string; href: string }): FileSystemEntry {
    return { id: recent.href, path: escapePath(recent.name), type: recent.type, href: recent.href }
}

export function releaseNames(releaseRecents: StoredReleaseRecent[]): ReadonlyMap<string, string> {
    return new Map(releaseRecents.map((recent) => [recent.id, recent.name]))
}

/**
 * What a rail card lists for a pane, before it becomes rows. Release names its records from the releases a person
 * opened and reads the server's recents, so its card waits for them. Every other pane lists its own local recents.
 */
export function railPaneEntries(
    pane: TodayRailPane,
    sources: {
        pinnedRecords: FileSystemEntry[]
        serverRecents: FileSystemEntry[]
        releaseRecents: StoredReleaseRecent[]
        localRecents: { type: string; name: string; href: string }[]
    }
): { pins: FileSystemEntry[]; recents: FileSystemEntry[]; readsServerRecents: boolean } {
    if (pane === 'release') {
        return {
            pins: releasePinEntries(sources.pinnedRecords, releaseNames(sources.releaseRecents)),
            recents: releaseRecentEntries(sources.serverRecents, sources.releaseRecents),
            readsServerRecents: true,
        }
    }
    return {
        pins: sources.pinnedRecords,
        recents: sources.localRecents.map(localRecentEntry),
        readsServerRecents: false,
    }
}

export function releaseRecentEntries(
    recents: FileSystemEntry[],
    releaseRecents: StoredReleaseRecent[]
): FileSystemEntry[] {
    const visits = releaseRecents.map((recent) => ({
        ...localRecentEntry(recent),
        ref: recent.id,
        last_viewed_at: new Date(recent.viewedAt).toISOString(),
    }))
    return [
        ...namedReleaseEntries(
            recents.filter((entry) => !!entry.ref),
            releaseNames(releaseRecents)
        ),
        ...visits,
    ].sort(
        (first, second) =>
            (Date.parse(second.last_viewed_at ?? '') || 0) - (Date.parse(first.last_viewed_at ?? '') || 0)
    )
}
