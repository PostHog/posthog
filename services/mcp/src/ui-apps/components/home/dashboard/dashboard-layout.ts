import type { HomeDashboardRef, HomeTile } from '../../../apps/home-data'
import { inferVisualizationType } from '../../infer-visualization'
import type { ReadyTileResult } from './tile-loader'

export const GRID_COLUMNS = 12
const UNPLACED_ROWS = 5

function clamp(value: number, low: number, high: number): number {
    return Math.min(Math.max(value, low), high)
}

export interface TilePlacement {
    column: string
    rows: number
    narrowRows: number
}

export function tilePlacement(tile: Pick<HomeTile, 'kind' | 'layout'>): TilePlacement {
    const isText = tile.kind === 'text'
    if (!tile.layout) {
        return { column: '1 / -1', rows: isText ? 2 : UNPLACED_ROWS, narrowRows: isText ? 2 : UNPLACED_ROWS }
    }
    const x = clamp(Math.round(tile.layout.x), 0, GRID_COLUMNS - 1)
    const w = clamp(Math.round(tile.layout.w), 1, GRID_COLUMNS - x)
    const h = Math.max(1, Math.round(tile.layout.h))
    return {
        column: `${x + 1} / span ${w}`,
        rows: h,
        narrowRows: isText ? Math.min(h, 4) : clamp(h, 3, 5),
    }
}

// A full-width panel placed after the returned index starts on a row line that no tile crosses,
// so the grid above it keeps its shape.
export function expandedPanelAfter(tiles: Pick<HomeTile, 'layout'>[], index: number): number {
    const layout = tiles[index]?.layout
    if (!layout) {
        return index
    }
    let cut = layout.y + layout.h
    let crossed = true
    while (crossed) {
        crossed = false
        for (const { layout: other } of tiles) {
            if (other && other.y < cut && other.y + other.h > cut) {
                cut = other.y + other.h
                crossed = true
            }
        }
    }
    return tiles.reduce(
        (last, tile, position) => (tile.layout && tile.layout.y < cut ? Math.max(last, position) : last),
        index
    )
}

export interface DashboardPickerGroups {
    pinned: HomeDashboardRef[]
    recent: HomeDashboardRef[]
}

function lastViewed(dashboard: HomeDashboardRef): number {
    const viewedAt = dashboard.last_viewed_at ? Date.parse(dashboard.last_viewed_at) : NaN
    return Number.isNaN(viewedAt) ? -Infinity : viewedAt
}

export function dashboardPickerGroups(
    dashboards: HomeDashboardRef[],
    current: { id: number; name: string } | null
): DashboardPickerGroups {
    const all =
        current && !dashboards.some((dashboard) => dashboard.id === current.id)
            ? [{ ...current, pinned: false, last_viewed_at: null }, ...dashboards]
            : dashboards
    return {
        pinned: all.filter((dashboard) => dashboard.pinned),
        recent: all.filter((dashboard) => !dashboard.pinned).sort((a, b) => lastViewed(b) - lastViewed(a)),
    }
}

export type TileChartKind = 'number' | 'trends' | 'funnel' | 'other' | 'unsupported'

function sourceQuery(query: Record<string, unknown> | null): Record<string, unknown> | null {
    if (query?.kind === 'InsightVizNode' && typeof query.source === 'object' && query.source !== null) {
        return query.source as Record<string, unknown>
    }
    return query
}

export function tileChartKind(result: ReadyTileResult): TileChartKind {
    if (!result.query) {
        return 'unsupported'
    }
    const kind = inferVisualizationType({ query: result.query, results: result.results, columns: result.columns })
    if (kind === null) {
        return 'unsupported'
    }
    if (kind === 'trends') {
        const filter = sourceQuery(result.query)?.trendsFilter as { display?: unknown } | undefined
        return filter?.display === 'BoldNumber' ? 'number' : 'trends'
    }
    return kind === 'funnel' ? 'funnel' : 'other'
}

export function boldNumberValue(results: unknown): number | null {
    const first: unknown = Array.isArray(results) ? results[0] : null
    if (typeof first !== 'object' || first === null) {
        return null
    }
    const series = first as { aggregated_value?: unknown; count?: unknown; data?: unknown }
    if (typeof series.aggregated_value === 'number') {
        return series.aggregated_value
    }
    if (typeof series.count === 'number') {
        return series.count
    }
    if (Array.isArray(series.data)) {
        return series.data.reduce<number>((sum, value) => sum + (typeof value === 'number' ? value : 0), 0)
    }
    return null
}

export function hasResults(result: ReadyTileResult): boolean {
    return !(Array.isArray(result.results) && result.results.length === 0)
}
