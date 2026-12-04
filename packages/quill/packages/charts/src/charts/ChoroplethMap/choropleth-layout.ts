import { geoCentroid, geoNaturalEarth1, geoPath, type GeoContext, type GeoPermissibleObjects } from 'd3-geo'

import type { MapGeography } from './geography'

export interface MapPlot {
    left: number
    top: number
    width: number
    height: number
}

export interface ProjectedArea {
    /** Each ring as flat x, y pairs in canvas pixels, after clipping at the antimeridian. */
    rings: Float32Array[]
    /** x0, y0, x1, y1 */
    bounds: [number, number, number, number]
    /** Where to draw the area as a dot, because its shape is too small to see. */
    dot: { x: number; y: number } | null
}

export interface MapLayout {
    /** Index-aligned with `MapGeography.areas`. */
    areas: ProjectedArea[]
    borders: Float32Array[]
    grid: HitGrid
}

interface HitGrid {
    left: number
    top: number
    cols: number
    rows: number
    cells: number[][]
}

const TINY_AREA_PX = 9
export const DOT_RADIUS = 3
const DOT_HIT_SLOP = 2
const GRID_CELL_PX = 24

function recordLines(path: ReturnType<typeof geoPath>, object: GeoPermissibleObjects): Float32Array[] {
    const lines: number[][] = []
    let current: number[] | null = null
    const recorder: GeoContext = {
        moveTo(x, y) {
            current = [x, y]
            lines.push(current)
        },
        lineTo(x, y) {
            current?.push(x, y)
        },
        closePath() {
            current = null
        },
        arc() {},
        beginPath() {},
    }
    path.context(recorder)(object)
    path.context(null)
    return lines.map((line) => Float32Array.from(line))
}

function ringBounds(rings: Float32Array[]): [number, number, number, number] {
    let x0 = Infinity
    let y0 = Infinity
    let x1 = -Infinity
    let y1 = -Infinity
    for (const ring of rings) {
        for (let i = 0; i < ring.length; i += 2) {
            x0 = Math.min(x0, ring[i])
            x1 = Math.max(x1, ring[i])
            y0 = Math.min(y0, ring[i + 1])
            y1 = Math.max(y1, ring[i + 1])
        }
    }
    return [x0, y0, x1, y1]
}

function hitBounds(area: ProjectedArea): [number, number, number, number] {
    if (!area.dot) {
        return area.bounds
    }
    const r = DOT_RADIUS + DOT_HIT_SLOP
    return [
        Math.min(area.bounds[0], area.dot.x - r),
        Math.min(area.bounds[1], area.dot.y - r),
        Math.max(area.bounds[2], area.dot.x + r),
        Math.max(area.bounds[3], area.dot.y + r),
    ]
}

function buildGrid(areas: ProjectedArea[], plot: MapPlot, hoverable: (index: number) => boolean): HitGrid {
    const cols = Math.max(1, Math.ceil(plot.width / GRID_CELL_PX))
    const rows = Math.max(1, Math.ceil(plot.height / GRID_CELL_PX))
    const cells: number[][] = Array.from({ length: cols * rows }, () => [])
    const clampCol = (x: number): number => Math.max(0, Math.min(cols - 1, Math.floor((x - plot.left) / GRID_CELL_PX)))
    const clampRow = (y: number): number => Math.max(0, Math.min(rows - 1, Math.floor((y - plot.top) / GRID_CELL_PX)))
    areas.forEach((area, index) => {
        if (!hoverable(index) || (area.rings.length === 0 && !area.dot)) {
            return
        }
        const [x0, y0, x1, y1] = hitBounds(area)
        for (let row = clampRow(y0); row <= clampRow(y1); row++) {
            for (let col = clampCol(x0); col <= clampCol(x1); col++) {
                cells[row * cols + col].push(index)
            }
        }
    })
    return { left: plot.left, top: plot.top, cols, rows, cells }
}

/** Projects every area into the plot once, so drawing and hit testing share the same pixels. */
export function computeMapLayout(geography: MapGeography, plot: MapPlot): MapLayout {
    const projection = geoNaturalEarth1().fitExtent(
        [
            [plot.left, plot.top],
            [plot.left + plot.width, plot.top + plot.height],
        ],
        geography.outline
    )
    const path = geoPath(projection)
    const areas = geography.areas.map((area): ProjectedArea => {
        const rings = recordLines(path, area.feature)
        const bounds = ringBounds(rings)
        let dot: ProjectedArea['dot'] = null
        if (area.id && !(path.area(area.feature) >= TINY_AREA_PX)) {
            const point = projection(area.center ?? geoCentroid(area.feature))
            dot = point && Number.isFinite(point[0]) && Number.isFinite(point[1]) ? { x: point[0], y: point[1] } : null
        }
        return { rings, bounds, dot }
    })
    const borders = geography.countryBorders ? recordLines(path, geography.countryBorders) : []
    return { areas, borders, grid: buildGrid(areas, plot, (index) => !!geography.areas[index].id) }
}

function ringsContain(rings: Float32Array[], x: number, y: number): boolean {
    let inside = false
    for (const ring of rings) {
        const n = ring.length
        for (let i = 0, j = n - 2; i < n; j = i, i += 2) {
            const xi = ring[i]
            const yi = ring[i + 1]
            const xj = ring[j]
            const yj = ring[j + 1]
            if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) {
                inside = !inside
            }
        }
    }
    return inside
}

/** Index of the area under (x, y), or -1. Dots win over shapes, because a dot marks an area too
 *  small to hit any other way. `showsDot` says which areas draw their dot. */
export function areaAt(layout: MapLayout, showsDot: (index: number) => boolean, x: number, y: number): number {
    const { grid } = layout
    const col = Math.floor((x - grid.left) / GRID_CELL_PX)
    const row = Math.floor((y - grid.top) / GRID_CELL_PX)
    if (col < 0 || row < 0 || col >= grid.cols || row >= grid.rows) {
        return -1
    }
    const reach = DOT_RADIUS + DOT_HIT_SLOP
    let shapeHit = -1
    for (const index of grid.cells[row * grid.cols + col]) {
        const area = layout.areas[index]
        if (area.dot && showsDot(index) && Math.hypot(x - area.dot.x, y - area.dot.y) <= reach) {
            return index
        }
        if (shapeHit < 0) {
            const [x0, y0, x1, y1] = area.bounds
            if (x >= x0 && x <= x1 && y >= y0 && y <= y1 && ringsContain(area.rings, x, y)) {
                shapeHit = index
            }
        }
    }
    return shapeHit
}
