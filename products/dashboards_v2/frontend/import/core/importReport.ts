import { slugify } from 'lib/utils/strings'

import { MAX_TILE_ROWS } from '../../dashboard/document/dashboardSchema'
import { type Dashboard, GRID, type TilePlace, type Tile } from '../../dashboard/document/dashboardTypes'
import type { TimeRange } from '../../filters/time/timeRangeSchema'
import { BUILT_IN_VIZ_SPECS, type ChartConfig, type ChartTarget } from '../../panels/chart/chartSpec'
import type { ContentPanel, SavedPanel } from '../../panels/core/panelSchema'
import { markdownSize } from '../../panels/markdown/markdownSpec'
import { withOwnTime } from '../../query/panelFilters'
import type { PanelQuery } from '../../query/querySchema'

export type ImportSource = 'grafana' | 'grafana-v2' | 'newrelic' | 'posthog' | 'dashboards-v2'

/**
 * - `mapped`: the tile shows what it showed before.
 * - `partial`: the tile runs, but something about it differs, such as a chart type we don't have.
 * - `unsupported`: the tile is a note that says why, with the original queries, so nothing is dropped silently.
 */
export type TileStatus = 'mapped' | 'partial' | 'unsupported'

export interface TileReport {
    tileId: string
    title: string
    from: string
    status: TileStatus
    reasons: string[]
}

/** The data the board reads. Whether this project has it is checked later, against the project. */
export interface ImportRequirements {
    events: string[]
    properties: string[]
    metrics: string[]
    logStreams: string[]
}

/** A dashboard variable. With `filter`, it became a variable filter; otherwise queries use the value it was saved with. */
export interface ImportedVariable {
    name: string
    kind: string
    value?: string
    filter?: boolean
}

export interface ImportReport {
    source: ImportSource
    tiles: TileReport[]
    queries: { total: number; translated: number }
    requires: ImportRequirements
    variables: ImportedVariable[]
    notes: string[]
}

export interface ImportResult {
    dashboard: Dashboard
    report: ImportReport
}

export interface ReportBuilder {
    report: ImportReport
    tile: (tile: TileReport) => void
    require: (kind: keyof ImportRequirements, name: string) => void
    query: (translated: boolean) => void
    note: (note: string) => void
    finish: () => ImportReport
}

export function reportBuilder(source: ImportSource): ReportBuilder {
    const requires = {
        events: new Set<string>(),
        properties: new Set<string>(),
        metrics: new Set<string>(),
        logStreams: new Set<string>(),
    }
    const report: ImportReport = {
        source,
        tiles: [],
        queries: { total: 0, translated: 0 },
        requires: { events: [], properties: [], metrics: [], logStreams: [] },
        variables: [],
        notes: [],
    }
    return {
        report,
        tile: (tile) => report.tiles.push(tile),
        require: (kind, name) => requires[kind].add(name),
        query: (translated) => {
            report.queries.total++
            report.queries.translated += translated ? 1 : 0
        },
        note: (note) => {
            if (!report.notes.includes(note)) {
                report.notes.push(note)
            }
        },
        finish: () => {
            report.requires = {
                events: [...requires.events].sort(),
                properties: [...requires.properties].sort(),
                metrics: [...requires.metrics].sort(),
                logStreams: [...requires.logStreams].sort(),
            }
            return report
        },
    }
}

export const plural = (count: number, one: string, many: string): string => `${count} ${count === 1 ? one : many}`

export function tileCounts(report: ImportReport): Record<TileStatus, number> {
    const counts: Record<TileStatus, number> = { mapped: 0, partial: 0, unsupported: 0 }
    for (const tile of report.tiles) {
        counts[tile.status]++
    }
    return counts
}

export function idMaker(prefix: string): (title: string) => string {
    const used = new Set<string>()
    const next = new Map<string, number>()
    return (title) => {
        const base = `${prefix}-${slugify(title.replace(/[^a-z0-9]+/gi, ' ')).slice(0, 40)}`.replace(/-+$/, '')
        let id = base
        let n = next.get(base) ?? 2
        while (used.has(id)) {
            id = `${base}-${n}`
            n++
        }
        next.set(base, n)
        used.add(id)
        return id
    }
}

/** Text from an export, made safe to put inside one line of a note's markdown. */
export const inline = (value: unknown): string =>
    String(value)
        .replace(/[`\r\n]+/g, ' ')
        .trim()

// Long queries would make a note taller than any tile it replaces.
const MAX_NOTE_QUERY = 1500

function fence(language: string, text: string): string {
    const body = text.length > MAX_NOTE_QUERY ? `${text.slice(0, MAX_NOTE_QUERY)}\n…` : text
    // A fence longer than any backtick run in the query, so the query can't close it early.
    const longest = Math.max(0, ...(body.match(/`+/g) ?? []).map((run) => run.length))
    const marks = '`'.repeat(Math.max(3, longest + 1))
    return `${marks}${language}\n${body}\n${marks}`
}

export function notePanel(
    title: string | undefined,
    heading: string,
    queries: { language: string; text: string }[]
): SavedPanel {
    const original = queries.map((query) => fence(query.language, query.text)).join('\n\n')
    return {
        type: 'markdown',
        ...(title ? { title } : {}),
        config: { text: original ? `${heading}\n\n${original}` : heading },
    }
}

// The query batch endpoint rejects a chart with more targets, and with it every other tile in the batch.
export const MAX_TARGETS = 26
export const MAX_LEGEND = 1000
export const MAX_REF_ID = 200

export function chartPanel(
    title: string | undefined,
    description: string | undefined,
    targets: { query: PanelQuery; legend?: string; refId: string }[],
    viz: ChartConfig['viz'],
    time?: TimeRange
): ContentPanel<ChartConfig> {
    const config: ChartConfig =
        targets.length === 1 && !targets[0].legend
            ? { query: targets[0].query, viz }
            : {
                  targets: targets.map(
                      (target): ChartTarget => ({
                          refId: target.refId,
                          query: target.query,
                          ...(target.legend ? { legend: target.legend } : {}),
                      })
                  ),
                  viz,
              }
    return {
        type: 'chart',
        ...(title ? { title } : {}),
        ...(description ? { description } : {}),
        config: time ? { ...config, filterOverrides: withOwnTime(config.filterOverrides, time) } : config,
    }
}

// The ISO 8601 forms the query batch endpoint's `datetime.fromisoformat` reads.
const ISO_TIME = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?$/

export function isBoardTime(end: string): boolean {
    return end === 'now' || /^now-\d+[smhdwMy]$/.test(end) || (ISO_TIME.test(end) && !Number.isNaN(Date.parse(end)))
}

const VIZ_SIZES: Record<string, { minW: number; minH: number }> = Object.fromEntries(
    BUILT_IN_VIZ_SPECS.map((spec) => [spec.type, spec.size])
)

/**
 * A tile at least as big as its panel allows, and no taller than a board allows. Growing a tile can make it overlap
 * the next one, which loading the board settles by moving tiles down.
 */
export function importedTile(id: string, place: TilePlace, panel: Tile['panel']): Tile {
    const min =
        panel.type === 'chart'
            ? VIZ_SIZES[(panel as ContentPanel<ChartConfig>).config.viz.type]
            : panel.type === 'markdown'
              ? markdownSize(panel)
              : undefined
    if (!min) {
        return { id, place: { ...place, h: Math.min(place.h, MAX_TILE_ROWS) }, panel }
    }
    const w = Math.max(place.w, min.minW)
    const x = Math.min(place.x, GRID.columns - w)
    const h = Math.min(Math.max(place.h, min.minH), MAX_TILE_ROWS)
    return { id, place: { x, y: place.y, w, h }, panel }
}

/** A record lookup that ignores inherited names such as `constructor`, since keys come from untrusted exports. */
export const own = <T>(record: Record<string, T>, key: string): T | undefined =>
    Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined

/** Parsed export JSON. The importers read it without a schema, so each field is checked where it's used. */
export type Json = any // eslint-disable-line @typescript-eslint/no-explicit-any

/** A whole number from an export field, or the fallback when it's missing, not a number, or not positive when asked. */
export function int(value: unknown, fallback: number, { positive = false }: { positive?: boolean } = {}): number {
    const n = Number(value)
    if (!Number.isFinite(n) || (positive && n <= 0)) {
        return fallback
    }
    return Math.round(n)
}

/** The report line for a chart type boards can't draw yet, shown as the nearest one they can. */
export const shownAs = (chart: string, as: 'bars' | 'lines' | 'a number' | 'a table'): string =>
    `There is no ${chart} yet, so it shows as ${as}.`
