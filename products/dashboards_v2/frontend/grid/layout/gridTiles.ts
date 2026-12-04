import {
    type SectionTile,
    type SectionPanel,
    type Tile,
    GRID,
    isSection,
    panelSize,
    sectionDescriptionRows,
} from '../../dashboard/document/dashboardTypes'
import { type SizeOf } from '../../panels/core/panelSpec'
import { type PlacedItem, bottomOf, placeTiles } from './placeTiles'

function minWidthOf(tile: Tile, sizeOf: SizeOf): number {
    const { minW } = panelSize(tile.panel, sizeOf)
    if (!isSection(tile)) {
        return minW
    }
    // Narrowing a section scales its tiles down, so it is only as narrow as its narrowest-allowed tile.
    return Math.max(minW, ...tile.panel.tiles.map((inner) => minWidthOf(inner, sizeOf)))
}

/** Scales rather than reflows, during a resize and after it, so the tiles land where they were drawn. */
export function resizeSection(tile: Tile, w: number, sizeOf: SizeOf): Tile {
    if (!isSection(tile) || tile.place.w === w) {
        return tile
    }
    const tiles = settleGrid(scaleTiles(tile.panel.tiles, tile.place.w, w, sizeOf), w, sizeOf)
    return { ...tile, place: { ...tile.place, w }, panel: { ...tile.panel, tiles } }
}

function scaleTiles(tiles: Tile[], from: number, to: number, sizeOf: SizeOf): Tile[] {
    if (from === to) {
        return tiles
    }
    return tiles.map((tile) => {
        const x = Math.round((tile.place.x * to) / from)
        const right = Math.round(((tile.place.x + tile.place.w) * to) / from)
        const w = Math.min(to, Math.max(right - x, minWidthOf(tile, sizeOf), 1))
        const scaled = { ...tile, place: { ...tile.place, x: Math.min(x, to - w), w } }
        if (!isSection(tile)) {
            return scaled
        }
        return { ...scaled, panel: { ...tile.panel, tiles: scaleTiles(tile.panel.tiles, tile.place.w, w, sizeOf) } }
    })
}

export function inReadingOrder(tiles: Tile[]): Tile[] {
    return [...tiles].sort((a, b) => a.place.y - b.place.y || a.place.x - b.place.x)
}

export function toPlacedItems(tiles: Tile[], sizeOf: SizeOf): PlacedItem[] {
    return tiles.map((tile) => {
        // A tile saved before its panel type's minimum size grew still opens at the minimum.
        const minW = minWidthOf(tile, sizeOf)
        if (isSection(tile)) {
            return { i: tile.id, ...tile.place, minW }
        }
        const h = Math.max(tile.place.h, panelSize(tile.panel, sizeOf).minH)
        return { i: tile.id, ...tile.place, w: Math.max(tile.place.w, minW), h, minW }
    })
}

function withPlaces(tiles: Tile[], placed: PlacedItem[]): Tile[] {
    const byId = new Map(placed.map((item) => [item.i, item]))
    return tiles.map((tile) => {
        const item = byId.get(tile.id)
        return item ? { ...tile, place: { ...tile.place, x: item.x, y: item.y, w: item.w, h: item.h } } : tile
    })
}

export function withSectionRows(tiles: Tile[], cols: number, rows: Record<string, number>, sizeOf: SizeOf): Tile[] {
    if (Object.keys(rows).length === 0) {
        return tiles
    }
    const sized = tiles.map((tile) => (rows[tile.id] ? { ...tile, place: { ...tile.place, h: rows[tile.id] } } : tile))
    return withPlaces(sized, placeTiles(toPlacedItems(sized, sizeOf), cols))
}

function sectionRows(section: SectionPanel): number {
    if (section.collapsed) {
        return GRID.collapsedSectionRows + sectionDescriptionRows(section)
    }
    return Math.max(contentRows(section), section.minRows ?? 0)
}

/** The rows an open section needs for its header, its padding and its tiles. It is never shorter than this. */
export function contentRows(section: SectionPanel): number {
    return (
        GRID.sectionChromeRows +
        sectionDescriptionRows(section) +
        Math.max(GRID.emptySectionRows, bottomOf(section.tiles.map((tile) => tile.place)))
    )
}

/** Brings one grid into shape, innermost first because a section's height comes from what is inside it. */
export function settleGrid(tiles: Tile[], cols: number, sizeOf: SizeOf): Tile[] {
    const sized = tiles.map((tile) => {
        const w = Math.max(1, Math.min(cols, tile.place.w))
        if (!isSection(tile)) {
            return { ...tile, place: { ...tile.place, w } }
        }
        const panel = { ...tile.panel, tiles: settleGrid(tile.panel.tiles, w, sizeOf) }
        return { ...tile, panel, place: { ...tile.place, w, h: sectionRows(panel) } }
    })
    return withPlaces(sized, placeTiles(toPlacedItems(sized, sizeOf), cols))
}

/** A tile wider than its column keeps its minimum width, and settling moves what it overlaps down. */
export function arrangeInColumns(tiles: Tile[], cols: number, columns: number, sizeOf: SizeOf): Tile[] {
    const count = Math.max(1, Math.min(columns, cols))
    const widths = Array.from(
        { length: count },
        (_, index) => Math.floor(cols / count) + (index < cols % count ? 1 : 0)
    )
    const ordered = inReadingOrder(tiles)
    let y = 0
    let rowHeight = 0
    return ordered.map((tile, index) => {
        const column = index % count
        if (column === 0) {
            y += rowHeight
            rowHeight = 0
        }
        rowHeight = Math.max(rowHeight, tile.place.h)
        const w = Math.min(cols, Math.max(widths[column], minWidthOf(tile, sizeOf)))
        const x = Math.min(
            cols - w,
            widths.slice(0, column).reduce((sum, width) => sum + width, 0)
        )
        return { ...tile, place: { x, y, w, h: tile.place.h } }
    })
}

/** Every tile full width, one under another in reading order: top to bottom, then left to right. */
export function stackTiles(tiles: Tile[], cols: number, sizeOf: SizeOf): Tile[] {
    const ordered = inReadingOrder(tiles)
    let y = 0
    return ordered.map((tile) => {
        const stacked = isSection(tile)
            ? stackSection(tile, cols, y, sizeOf)
            : { ...tile, place: { x: 0, y, w: cols, h: stackedRows(tile, sizeOf) } }
        y += stacked.place.h
        return stacked
    })
}

function stackedRows(tile: Tile, sizeOf: SizeOf): number {
    const range = panelSize(tile.panel, sizeOf).stackedRows
    if (!range) {
        return tile.place.h
    }
    return Math.min(range.max, Math.max(range.min, tile.place.h))
}

function stackSection(tile: SectionTile, cols: number, y: number, sizeOf: SizeOf): Tile {
    const panel = { ...tile.panel, tiles: stackTiles(tile.panel.tiles, cols, sizeOf) }
    return { ...tile, panel, place: { x: 0, y, w: cols, h: sectionRows(panel) } }
}

/**
 * Puts `tile` into a grid at a cell, by the same rules a drag inside that grid follows. The grid shows this
 * result as its preview while a tile from elsewhere hovers over it, so the preview and the drop cannot differ.
 * A grid narrower than the tile's minimum width does not take it, and comes back unchanged.
 */
export function dropIntoGrid(tiles: Tile[], cols: number, tile: Tile, x: number, y: number, sizeOf: SizeOf): Tile[] {
    if (minWidthOf(tile, sizeOf) > cols) {
        return tiles
    }
    const w = Math.min(tile.place.w, cols)
    // A section that lands narrower reflows its own tiles, which changes its height, so the preview uses the result.
    const [sized] = settleGrid([{ ...tile, place: { ...tile.place, w } }], w, sizeOf)
    const dropped = { ...sized, place: { ...sized.place, x: Math.max(0, Math.min(cols - w, x)), y: Math.max(0, y) } }
    const next = [...tiles, dropped]
    const placed = placeTiles(toPlacedItems(next, sizeOf), cols, {
        activeId: tile.id,
        kind: 'drag',
        baseline: toPlacedItems(tiles, sizeOf),
    })
    return withPlaces(next, placed)
}
