import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import type { NotebookAppBlockApi, NotebookAppReleaseApi, WidgetFrameApi } from '../generated/api.schemas'
import type {
    CanvasInput,
    NotebookCanvasSession,
    WidgetFrameSession,
} from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { dropdownOptions, queryChoices, sqlChoiceSource } from './notebookAppChoices'
import { appSourceCells } from './notebookAppLayout'
import { type PublishedRunResult, savedQueryResult } from './notebookAppPublishedResults'
import type { ViewerOutput, ViewerQueryState } from './notebookAppViewerLogic'

export function viewerCanvasInputs(
    variables: NotebookVariable[],
    release: NotebookAppReleaseApi,
    outputs: Record<string, ViewerOutput>,
    publishedResults: Record<string, PublishedRunResult>
): CanvasInput[] {
    const cells = new Map(appSourceCells(release.markdown).map((cell) => [cell.id, cell]))
    return variables.map((variable) => {
        const input = release.layout.blocks.find((block) => block.kind === 'input' && block.variable === variable.name)
        let choices = null
        if (input?.input_kind === 'query_select') {
            const nodeId = input.node_id ?? ''
            const attributes = sqlChoiceSource(cells.get(nodeId))
            const saved = attributes && savedQueryResult(attributes, publishedResults[nodeId])
            const result = outputs[nodeId]?.result ?? (saved && typeof saved === 'object' ? saved.result : undefined)
            choices = result
                ? queryChoices(result.columns, result.results, input.option_column ?? '', !!result.hasMore)
                : null
        }
        return {
            ...variable,
            label: input?.title || variable.name,
            kind: input?.input_kind,
            options: input ? dropdownOptions(input, choices) : undefined,
            min: input?.min,
            max: input?.max,
            step: input?.step,
        }
    })
}

export function viewerWidgetSession(
    outputs: Record<string, ViewerOutput>,
    widgetId: string,
    versionId: string | null,
    canvasExports?: NotebookAppBlockApi['canvas_exports'],
    controls?: Omit<NotebookCanvasSession, 'frames'>,
    states: Record<string, ViewerQueryState> = {}
): WidgetFrameSession {
    const frames = viewerWidgetFrames(outputs, widgetId, versionId)
    const sourceStates = Object.entries(states)
        .filter(([nodeId, state]) =>
            (state.widgetSlots ?? outputs[nodeId]?.widgetSlots)?.some(
                (slot) => slot.node_id === widgetId && slot.version_id === versionId
            )
        )
        .map(([, state]) => state)
    const revisions = Object.assign(
        Object.create(null) as Record<string, string>,
        Object.fromEntries(
            Array.from(frames, ([name, { sourceNodeId, runId, output }]) => [
                name,
                JSON.stringify([sourceNodeId, runId, output.generation]),
            ])
        )
    )
    for (const entry of canvasExports ?? []) {
        if (states[entry.source_node_id]?.error) {
            revisions[entry.slot] = 'error'
        }
    }
    return {
        revision: JSON.stringify(revisions),
        queryState: {
            loading: sourceStates.some((state) => state.loading),
            error: sourceStates.some((state) => state.error)
                ? 'Could not refresh data for this widget. Any displayed results are from an earlier run.'
                : undefined,
        },
        canvas:
            canvasExports && controls
                ? {
                      ...controls,
                      frames: revisions,
                      exports: canvasExports,
                      availableFrames: Array.from(frames.keys()),
                      pendingFrames: canvasExports
                          .filter((entry) => states[entry.source_node_id]?.loading)
                          .map((entry) => entry.slot),
                  }
                : undefined,
        read: async (slot, offset, limit, load) => {
            const source = canvasExports?.find((entry) => entry.slot === slot)
            const state = source && states[source.source_node_id]
            const viewer = frames.get(slot)
            if (
                canvasExports &&
                (!viewer ||
                    !canvasExports.some((entry) => entry.slot === slot && entry.source_node_id === viewer.sourceNodeId))
            ) {
                throw new Error('This dataframe is unavailable for this canvas release.')
            }
            if (!viewer && (state?.error || state?.loading)) {
                throw new Error(
                    state.loading
                        ? 'This source is updating. Wait for it to finish.'
                        : 'This source could not be refreshed.'
                )
            }
            if (!viewer) {
                return await load(offset, limit)
            }
            const frame = await load(0, 0, viewer.runId)
            if (frame.runId !== viewer.runId) {
                throw new Error('The widget source run changed. Refresh the app to load the new binding.')
            }
            return viewerWidgetPage(frame, viewer.sourceNodeId, viewer.output, offset, limit)
        },
    }
}

export function viewerWidgetFrames(
    outputs: Record<string, ViewerOutput>,
    widgetId: string,
    versionId: string | null | undefined
): Map<string, { sourceNodeId: string; runId: string; output: ViewerOutput }> {
    const frames = new Map<string, { sourceNodeId: string; runId: string; output: ViewerOutput }>()
    for (const [sourceNodeId, output] of Object.entries(outputs)) {
        for (const binding of output.widgetSlots) {
            if (binding.node_id === widgetId && binding.version_id === versionId && binding.run_id) {
                frames.set(binding.slot, { sourceNodeId, runId: binding.run_id, output })
            }
        }
    }
    return frames
}

export function viewerWidgetPage(
    frame: WidgetFrameApi,
    sourceNodeId: string,
    { result }: ViewerOutput,
    offset: number,
    limit: number
): WidgetFrameApi {
    if (frame.sourceNodeId !== sourceNodeId) {
        throw new Error('The widget input changed. Refresh the app to load the new binding.')
    }
    validateWidgetColumns(frame.columns, result)
    if (offset >= 5000) {
        throw new Error('Widget data is limited to 5,000 rows per dataframe.')
    }
    const encoder = new TextEncoder()
    let bytes = encoder.encode(JSON.stringify({ name: frame.name, columns: frame.columns })).byteLength
    const rows: unknown[][] = []
    for (const values of result.results.slice(offset, Math.min(offset + limit, 5000))) {
        if (!Array.isArray(values) || values.length !== frame.columns.length) {
            throw new Error('The filtered rows do not match the widget columns.')
        }
        const row = values.map((value: unknown) => {
            if (value === null || typeof value === 'number' || typeof value === 'boolean') {
                return value
            }
            return (typeof value === 'string' ? value : (JSON.stringify(value) ?? '')).slice(0, 4096)
        })
        bytes += encoder.encode(JSON.stringify(row)).byteLength
        if (bytes > 512 * 1024) {
            if (!rows.length) {
                throw new Error('A filtered row is too large for the widget.')
            }
            break
        }
        rows.push(row)
    }
    const end = offset + rows.length
    return {
        name: frame.name,
        runId: frame.runId,
        columns: frame.columns,
        rows,
        offset,
        includedRowCount: rows.length,
        totalRowCount: result.results.length,
        nextOffset: end < Math.min(result.results.length, 5000) ? end : null,
        truncated: end < result.results.length || !!result.hasMore,
    }
}

function validateWidgetColumns(columns: WidgetFrameApi['columns'], result: ViewerOutput['result']): void {
    if (
        result.columns?.length !== columns.length ||
        columns.some(
            ({ name, type }, index) =>
                name !== result.columns?.[index] || (type !== 'unknown' && type !== result.types?.[index]?.[1])
        )
    ) {
        throw new Error('The filtered columns changed. Update the widget input to use this result.')
    }
}

export function parseWidgetQueryResponse(text: string): unknown {
    if (!/\d{16}/.test(text)) {
        return JSON.parse(text)
    }
    // Consume quoted JSON strings whole so digits inside strings and object keys stay untouched.
    const tokens = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g
    const exact = text.replace(tokens, (token) =>
        token[0] !== '"' && /^-?\d{16,}$/.test(token) && !Number.isSafeInteger(Number(token))
            ? '"' + token + '"'
            : token
    )
    return JSON.parse(exact)
}
