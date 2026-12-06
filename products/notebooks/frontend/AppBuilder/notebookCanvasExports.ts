import type { NotebookFrameNodeSummary } from 'scenes/notebooks/Nodes/notebookNodeContent'

import type { WidgetStatusApi } from '../generated/api.schemas'

export interface CanvasExportOption {
    slot: string
    source: NotebookFrameNodeSummary
}

export function canvasExportOptions(
    sources: NotebookFrameNodeSummary[],
    status: Pick<WidgetStatusApi, 'input_contract' | 'input_bindings'> | null
): CanvasExportOption[] {
    if (!status) {
        return []
    }
    const mappedNames = new Set<string>()
    const slots = new Set(status.input_contract.map((input) => input.slot))
    const mapped = status.input_contract.flatMap((input) => {
        const name = status.input_bindings[input.slot]?.source ?? (input.sourceName || input.slot)
        mappedNames.add(name)
        const source = sources.find((candidate) => candidate.name === name)
        return source ? [{ slot: input.slot, source }] : []
    })
    return [
        ...mapped,
        ...sources
            .filter((source) => !mappedNames.has(source.name) && !slots.has(source.name))
            .map((source) => ({ slot: source.name, source })),
    ]
}
