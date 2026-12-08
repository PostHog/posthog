import { objectsEqual } from 'lib/utils/objects'

import { type Dashboard, type SavedFilter, type Tile, isGridTab, isSectionPanel } from '../document/dashboardTypes'

type PlacedTile = { tile: Tile; parentId: string }

function placedTiles(tiles: Tile[], parentId: string, into: Map<string, PlacedTile>): Map<string, PlacedTile> {
    for (const tile of tiles) {
        into.set(tile.id, { tile, parentId })
        if (isSectionPanel(tile.panel)) {
            placedTiles(tile.panel.tiles, tile.id, into)
        }
    }
    return into
}

function tilesOf(dashboard: Dashboard): Map<string, PlacedTile> {
    const tiles = new Map<string, PlacedTile>()
    for (const tab of dashboard.tabs) {
        if (isGridTab(tab)) {
            placedTiles(tab.tiles, tab.id, tiles)
        }
    }
    return tiles
}

function tileName(tile: Tile): string {
    const { panel } = tile
    if (panel.title) {
        return `"${panel.title}"`
    }
    return isSectionPanel(panel) ? 'a section' : `a ${panel.type} tile`
}

// A section's tiles are compared one by one, so its own content leaves them out.
function panelContent({ panel }: Tile): unknown {
    const { colorTheme: _, ...appearance } = panel.appearance ?? {}
    return { ...panel, appearance, ...(isSectionPanel(panel) ? { tiles: undefined } : {}) }
}

/** What changed between two versions of a dashboard, one sentence per change, for a person to read. */
export function describeChanges(before: Dashboard, after: Dashboard): string[] {
    const changes: string[] = []
    if (before.title !== after.title) {
        changes.push(`Renamed the dashboard to "${after.title}"`)
    }
    if (before.description !== after.description) {
        changes.push('Changed the description')
    }

    const tabsBefore = new Map(before.tabs.map((tab) => [tab.id, tab]))
    const tabsAfter = new Map(after.tabs.map((tab) => [tab.id, tab]))
    for (const tab of after.tabs) {
        const old = tabsBefore.get(tab.id)
        if (!old) {
            changes.push(`Added the "${tab.title}" tab`)
        } else if (old.title !== tab.title) {
            changes.push(`Renamed the "${old.title}" tab to "${tab.title}"`)
        }
    }
    for (const tab of before.tabs) {
        if (!tabsAfter.has(tab.id)) {
            changes.push(`Removed the "${tab.title}" tab`)
        }
    }
    const keptBefore = before.tabs.filter((tab) => tabsAfter.has(tab.id)).map((tab) => tab.id)
    const keptAfter = after.tabs.filter((tab) => tabsBefore.has(tab.id)).map((tab) => tab.id)
    if (!objectsEqual(keptBefore, keptAfter)) {
        changes.push('Reordered the tabs')
    }

    const tilesBefore = tilesOf(before)
    const tilesAfter = tilesOf(after)
    for (const [id, { tile, parentId }] of tilesAfter) {
        const old = tilesBefore.get(id)
        if (!old) {
            changes.push(`Added ${tileName(tile)}`)
            continue
        }
        if (old.parentId !== parentId) {
            changes.push(`Moved ${tileName(tile)} to another tab or section`)
        } else if (!objectsEqual(old.tile.place, tile.place)) {
            changes.push(`Moved or resized ${tileName(tile)}`)
        }
        if (old.tile.panel.appearance?.colorTheme !== tile.panel.appearance?.colorTheme) {
            changes.push(`Changed the color theme of ${tileName(tile)}`)
        }
        if (!objectsEqual(panelContent(old.tile), panelContent(tile))) {
            changes.push(`Changed ${tileName(tile)}`)
        }
    }
    for (const [id, { tile }] of tilesBefore) {
        if (!tilesAfter.has(id)) {
            changes.push(`Removed ${tileName(tile)}`)
        }
    }

    changes.push(...describeFilterChanges(before.filters ?? [], after.filters ?? []))
    if ((before.showFilterBar !== false) !== (after.showFilterBar !== false)) {
        changes.push(after.showFilterBar !== false ? 'Showed the filter bar to everyone' : 'Hid the filter bar')
    }
    if (before.colorTheme !== after.colorTheme) {
        changes.push('Changed the color theme')
    }
    if (!objectsEqual(before.annotations ?? {}, after.annotations ?? {})) {
        changes.push('Changed how charts show annotations')
    }
    if (before.hoverTooltips !== after.hoverTooltips) {
        changes.push('Changed the hover tooltips')
    }
    return changes
}

function describeFilterChanges(before: SavedFilter[], after: SavedFilter[]): string[] {
    const changes: string[] = []
    const name = (filter: SavedFilter): string => `the "${filter.label ?? filter.type}" filter`
    const old = new Map(before.map((filter) => [filter.id, filter]))
    for (const filter of after) {
        const was = old.get(filter.id)
        if (!was) {
            changes.push(`Added ${name(filter)}`)
            continue
        }
        if (!!was.locked !== !!filter.locked) {
            changes.push(`${filter.locked ? 'Locked' : 'Unlocked'} ${name(filter)}`)
        }
        const { locked: _, ...rest } = filter
        const { locked: __, ...wasRest } = was
        if (!objectsEqual(rest, wasRest)) {
            changes.push(`Changed ${name(filter)}`)
        }
    }
    const kept = new Set(after.map((filter) => filter.id))
    for (const filter of before) {
        if (!kept.has(filter.id)) {
            changes.push(`Removed ${name(filter)}`)
        }
    }
    return changes
}
