import { type DashboardDocument, isSectionPanel } from '../../dashboard/document/dashboardTypes'
import { loadDashboard, saveDashboard } from '../../dashboard/document/sharedPanels'
import { allTiles } from '../../dashboard/document/tileTree'
import { isDashboardDocument, validateDashboard } from '../../dashboard/document/validateDashboard'
import type { FilterSpec } from '../../filters/filterSpec'
import { TIME_FILTER_SPEC } from '../../filters/time/timeFilterSpec'
import { variableFilterSpec } from '../../filters/variable/variableFilterSpec'
import { DEFAULT_PANELS } from '../../panels/defaultPanels'
import { type ImportResult, reportBuilder } from '../core/importReport'
import { importGrafana, isGrafana } from '../grafana/grafanaImport'
import { importNewRelic, isNewRelic } from '../newrelic/newRelicImport'

export type { ImportResult } from '../core/importReport'

// The boards API refuses a larger document, measured as Python's `json.dumps` writes it, and so every autosave would fail.
const MAX_BOARD_SPEC_BYTES = 1_000_000
// Postgres can't store either in jsonb, so the boards API refuses a document holding one.
const NUL = /\u0000/
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/

/** Why the boards API would refuse to save the board, as its `check_size` and `check_storable` do. */
function saveProblem(result: ImportResult): string | null {
    let unstorable = false
    const json = JSON.stringify(saveDashboard(result.dashboard), (key: string, value: unknown) => {
        for (const text of typeof value === 'string' ? [key, value] : [key]) {
            unstorable ||= NUL.test(text) || LONE_SURROGATE.test(text)
        }
        return value
    })
    if (unstorable) {
        return "This board contains a character that can't be saved, such as a null character. Remove it from the export and try again."
    }
    // `json.dumps` writes each UTF-16 unit above ASCII as a six-character `\uXXXX` escape.
    const size = json.length + 5 * (json.match(/[^\x00-\x7f]/g)?.length ?? 0)
    if (size > MAX_BOARD_SPEC_BYTES) {
        return 'This board is too large to save. Remove some text panels or tiles from the export and try again.'
    }
    return null
}

/**
 * Reads a pasted or uploaded export and converts it with the importer for its source. Text before the JSON, such as
 * a line copied along with it, is skipped.
 */
export function importDashboard(
    text: string,
    filters: FilterSpec[] = [TIME_FILTER_SPEC, variableFilterSpec()]
): ImportResult | { error: string } {
    const result = convert(text)
    if ('error' in result) {
        return result
    }
    // A tile the query batch endpoint rejects fails every other tile's query in the same batch, so it can't open.
    const [problem] = validateDashboard(result.dashboard, DEFAULT_PANELS, filters)
    if (problem) {
        return { error: `This board can't be opened: ${problem.path}: ${problem.message}` }
    }
    const unsaveable = saveProblem(result)
    return unsaveable ? { error: unsaveable } : result
}

function convert(text: string): ImportResult | { error: string } {
    const parsed = parseJson(text)
    if (parsed === undefined) {
        return { error: "This isn't JSON. Paste a PostHog, Grafana or New Relic dashboard export." }
    }
    if (isDashboardDocument(parsed)) {
        return fromDashboardsV2(parsed)
    }
    try {
        if (isNewRelic(parsed)) {
            return importNewRelic(parsed)
        }
        if (isGrafana(parsed)) {
            return importGrafana(parsed)
        }
    } catch {
        // The importers read untrusted JSON without checking every field, so a malformed export throws a raw error.
        return { error: "Part of this export isn't in the shape a Grafana or New Relic export has." }
    }
    return { error: "This doesn't look like a PostHog, Grafana or New Relic dashboard export." }
}

function fromDashboardsV2(document: DashboardDocument): ImportResult {
    const dashboard = loadDashboard(document)
    const report = reportBuilder('dashboards-v2')
    for (const tile of allTiles(dashboard)) {
        if (!isSectionPanel(tile.panel)) {
            report.tile({
                tileId: tile.id,
                title: tile.panel.title ?? '',
                from: tile.panel.type,
                status: 'mapped',
                reasons: [],
            })
        }
    }
    return { dashboard, report: report.finish() }
}

function parseJson(text: string): any | undefined {
    for (const start of [0, text.indexOf('{')]) {
        if (start < 0) {
            continue
        }
        try {
            return JSON.parse(text.slice(start))
        } catch {
            continue
        }
    }
    return undefined
}
