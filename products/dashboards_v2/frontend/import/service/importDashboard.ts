import { dashboardDocumentSchema, fitDescription } from '../../dashboard/document/dashboardSchema'
import { type DashboardDocument, isSectionPanel } from '../../dashboard/document/dashboardTypes'
import { loadDashboard, saveDashboard } from '../../dashboard/document/sharedPanels'
import { allTiles } from '../../dashboard/document/tileTree'
import { isDashboardDocument, validateDashboard } from '../../dashboard/document/validateDashboard'
import type { FilterSpec } from '../../filters/filterSpec'
import { TIME_FILTER_SPEC } from '../../filters/time/timeFilterSpec'
import { variableFilterSpec } from '../../filters/variable/variableFilterSpec'
import type { PanelTypeSpec } from '../../panels/core/panelSpec'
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
 * Reads a pasted or uploaded export and converts it with the importer for its source. Text around the JSON, such as
 * a line or a code fence copied along with it, is skipped. `filters` and `panels` are the kinds the host's boards can
 * hold.
 */
export function importDashboard(
    text: string,
    filters: FilterSpec[] = [TIME_FILTER_SPEC, variableFilterSpec()],
    panels: PanelTypeSpec[] = DEFAULT_PANELS
): ImportResult | { error: string } {
    try {
        const result = convert(text, filters, panels)
        return 'error' in result ? result : checkedImport(result, filters, panels)
    } catch (error) {
        // Checking and serializing recurse once per level, so a deeply nested value overflows the stack.
        if (error instanceof RangeError) {
            return { error: 'This export is nested too deeply to open.' }
        }
        throw error
    }
}

/** The converted board, or why it can't be opened or saved. */
export function checkedImport(
    result: ImportResult,
    filters: FilterSpec[] = [TIME_FILTER_SPEC, variableFilterSpec()],
    panels: PanelTypeSpec[] = DEFAULT_PANELS
): ImportResult | { error: string } {
    // A tile the query batch endpoint rejects fails every other tile's query in the same batch, so it can't open.
    // The saved form is checked, because a loaded tile carries its shared panel's content next to its `ref`.
    const [problem] = validateDashboard(saveDashboard(result.dashboard), panels, filters)
    if (problem) {
        return { error: `This board can't be opened: ${problem.path}: ${problem.message}` }
    }
    const unsaveable = saveProblem(result)
    return unsaveable ? { error: unsaveable } : result
}

function convert(text: string, filters: FilterSpec[], panels: PanelTypeSpec[]): ImportResult | { error: string } {
    const parsed = parseJson(text)
    if (parsed === undefined) {
        return { error: "This isn't JSON. Paste a PostHog, Grafana or New Relic dashboard export." }
    }
    if (looksLikeDashboardsV2(parsed)) {
        const known = Object.fromEntries(Object.entries(parsed).filter(([key]) => IMPORTED_KEYS.has(key)))
        // Checked before loading, because loading drops a tile whose shared panel is missing without a word.
        const [problem] = validateDashboard(known, panels, filters)
        if (problem) {
            return { error: `This board can't be opened: ${problem.path}: ${problem.message}` }
        }
        if (!isDashboardDocument(known)) {
            return { error: "This board can't be opened." }
        }
        return fromDashboardsV2(known)
    }
    try {
        if (isNewRelic(parsed)) {
            return importNewRelic(parsed)
        }
        if (isGrafana(parsed)) {
            return importGrafana(parsed)
        }
    } catch (error) {
        if (error instanceof RangeError) {
            throw error
        }
        // The importers read untrusted JSON without checking every field, so a malformed export throws a raw error.
        return { error: "Part of this export isn't in the shape a Grafana or New Relic export has." }
    }
    return { error: "This doesn't look like a PostHog, Grafana or New Relic dashboard export." }
}

// A v2 export always carries both, and no Grafana or New Relic export carries `version` with `tabs`.
function looksLikeDashboardsV2(parsed: unknown): parsed is Record<string, unknown> {
    return (
        typeof parsed === 'object' &&
        parsed !== null &&
        'version' in parsed &&
        'tabs' in parsed &&
        Array.isArray(parsed.tabs)
    )
}

// The viewer's access is the server's to say, and keys the schema doesn't know would be saved with the board.
const IMPORTED_KEYS = new Set(Object.keys(dashboardDocumentSchema.shape).filter((key) => key !== 'user_access_level'))

function fromDashboardsV2({ description, ...document }: DashboardDocument): ImportResult {
    const dashboard = loadDashboard({ ...document, description: fitDescription(description) })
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
    const start = text.indexOf('{')
    const end = text.lastIndexOf('}') + 1
    for (const candidate of start < 0 ? [text] : [text, text.slice(start), text.slice(start, end)]) {
        try {
            return JSON.parse(candidate)
        } catch {
            continue
        }
    }
    return undefined
}
