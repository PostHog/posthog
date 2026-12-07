import { inReadingOrder } from '../../grid/layout/gridTiles'
import type { ColorThemeId, SavedPanel } from '../../panels/core/panelSchema'
import { type Dashboard, type Tile, isGridTab, isSection, isSectionPanel } from './dashboardTypes'

export function everyTile(tiles: Tile[]): Tile[] {
    return tiles.flatMap((tile) => (isSection(tile) ? [tile, ...everyTile(tile.panel.tiles)] : [tile]))
}

/** The tiles a slideshow steps through: every content tile in reading order, with a section's tiles in its place. */
/** The content tiles in reading order, each with the color theme of the nearest section around it that picks one. */
export function contentTilesInOrder(
    tiles: Tile[],
    sectionThemeId?: ColorThemeId
): { id: string; panel: SavedPanel; sectionThemeId?: ColorThemeId }[] {
    return inReadingOrder(tiles).flatMap(({ id, panel }) =>
        isSectionPanel(panel)
            ? contentTilesInOrder(panel.tiles, panel.appearance?.colorTheme ?? sectionThemeId)
            : [{ id, panel, sectionThemeId }]
    )
}

export function allTiles(dashboard: Dashboard): Tile[] {
    return everyTile(dashboard.tabs.flatMap((tab) => (isGridTab(tab) ? tab.tiles : [])))
}

export function findTile(dashboard: Dashboard, id: string): Tile | null {
    return allTiles(dashboard).find((tile) => tile.id === id) ?? null
}

function changeTiles(tiles: Tile[], matches: (tile: Tile) => boolean, change: (tile: Tile) => Tile | null): Tile[] {
    return tiles.flatMap((tile) => {
        // A matching section's own tiles may match too, so they change first.
        const inner = isSection(tile)
            ? { ...tile, panel: { ...tile.panel, tiles: changeTiles(tile.panel.tiles, matches, change) } }
            : tile
        if (!matches(tile)) {
            return [inner]
        }
        const next = change(inner)
        return next ? [next] : []
    })
}

/** Replaces every matching tile wherever it sits, at any depth. Returning null removes it. */
export function changeTilesWhere(
    dashboard: Dashboard,
    matches: (tile: Tile) => boolean,
    change: (tile: Tile) => Tile | null
): Dashboard {
    return {
        ...dashboard,
        tabs: dashboard.tabs.map((tab) =>
            isGridTab(tab) ? { ...tab, tiles: changeTiles(tab.tiles, matches, change) } : tab
        ),
    }
}

export function changeTileEverywhere(dashboard: Dashboard, id: string, change: (tile: Tile) => Tile | null): Dashboard {
    return changeTilesWhere(dashboard, (tile) => tile.id === id, change)
}
