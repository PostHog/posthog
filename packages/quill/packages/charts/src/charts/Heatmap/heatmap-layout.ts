import type { DensityColorScale } from '../../core/density-ramp'
import type { ChartDimensions } from '../../core/types'

export type HeatmapColorScale = DensityColorScale

/** Uniform grid layout of the heatmap plot area. Rows index bottom-to-top: row 0 is the
 *  bottom row, matching an ascending value axis (smallest bucket at the bottom). */
export interface HeatmapLayout {
    cols: number
    rows: number
    colWidth: number
    rowHeight: number
    plotLeft: number
    plotTop: number
    plotWidth: number
    plotHeight: number
}

export function computeHeatmapLayout(dimensions: ChartDimensions, cols: number, rows: number): HeatmapLayout {
    return {
        cols,
        rows,
        colWidth: cols > 0 ? dimensions.plotWidth / cols : 0,
        rowHeight: rows > 0 ? dimensions.plotHeight / rows : 0,
        plotLeft: dimensions.plotLeft,
        plotTop: dimensions.plotTop,
        plotWidth: dimensions.plotWidth,
        plotHeight: dimensions.plotHeight,
    }
}

export interface CellRect {
    x: number
    y: number
    width: number
    height: number
}

/** Pixel rect of the cell at (colIndex, rowIndex). Row 0 is the bottom row. */
export function cellRect(layout: HeatmapLayout, colIndex: number, rowIndex: number): CellRect {
    return {
        x: layout.plotLeft + colIndex * layout.colWidth,
        y: layout.plotTop + layout.plotHeight - (rowIndex + 1) * layout.rowHeight,
        width: layout.colWidth,
        height: layout.rowHeight,
    }
}

/** Row index under a canvas y pixel, or -1 outside the plot. Row 0 is the bottom row. */
export function rowAtY(layout: HeatmapLayout, y: number): number {
    if (layout.rows === 0 || layout.rowHeight <= 0) {
        return -1
    }
    const row = rawRowAtY(layout, y)
    return row >= 0 && row < layout.rows ? row : -1
}

/** Like `rowAtY`, but pixels beyond the plot clamp to the edge rows — for gestures (brush
 *  releases) that legitimately end outside the plot area. */
export function rowAtYClamped(layout: HeatmapLayout, y: number): number {
    if (layout.rows === 0 || layout.rowHeight <= 0) {
        return -1
    }
    return Math.max(0, Math.min(layout.rows - 1, rawRowAtY(layout, y)))
}

// Bottom-up row index for a canvas y pixel, unbounded — callers apply their own edge policy.
function rawRowAtY(layout: HeatmapLayout, y: number): number {
    return Math.floor((layout.plotTop + layout.plotHeight - y) / layout.rowHeight)
}

export function maxCellValue(cells: number[][]): number {
    let max = 0
    for (const row of cells) {
        for (const value of row) {
            if (Number.isFinite(value) && value > max) {
                max = value
            }
        }
    }
    return max
}
