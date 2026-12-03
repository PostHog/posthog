import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'
import { objectsEqual } from 'lib/utils/objects'
import {
    buildNotebookDependencyGraph,
    collectDependencyNodeIds,
    type NotebookDependencyNode,
} from 'scenes/notebooks/Nodes/notebookNodeContent'
import { buildMarkdownNotebookContent } from 'scenes/notebooks/Notebook/markdownNotebookV2'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { appSourceCells } from './notebookAppLayout'
import type { PrivateCellState, ViewerOutput } from './notebookAppViewerLogic'

export interface NotebookAppSource {
    nodeId: string
    slots: string[]
    cell?: NotebookBlockNode
    calculation?: NotebookDependencyNode
    upstream: NotebookDependencyNode[]
}

export function notebookAppSources(markdown: string, layout: NotebookAppLayoutApi): NotebookAppSource[] {
    const graph = buildNotebookDependencyGraph(buildMarkdownNotebookContent(markdown))
    const cells = new Map(appSourceCells(markdown).map((cell) => [cell.id, cell]))
    const bindings = new Map<string, Set<string>>()
    for (const block of layout.blocks) {
        const sources = block.canvas_exports ?? (block.node_id ? [{ slot: '', source_node_id: block.node_id }] : [])
        for (const source of sources) {
            const slots = bindings.get(source.source_node_id) ?? new Set<string>()
            if (source.slot) {
                slots.add(source.slot)
            }
            bindings.set(source.source_node_id, slots)
        }
    }
    return Array.from(bindings, ([nodeId, slots]) => {
        const dependencies = collectDependencyNodeIds(graph, nodeId, 'upstream')
        dependencies.delete(nodeId)
        return {
            nodeId,
            slots: Array.from(slots),
            cell: cells.get(nodeId),
            calculation: graph.nodesById[nodeId],
            upstream: graph.nodes.filter((node) => dependencies.has(node.nodeId)),
        }
    })
}

export function sourceResultStatus(
    cell: NotebookBlockNode,
    variables: NotebookVariable[],
    output?: ViewerOutput,
    privateCell?: PrivateCellState,
    stale = false
): string {
    if (privateCell?.loading) {
        return 'Updating privately in this session'
    }
    if (privateCell?.error) {
        return 'Private calculation failed: run this source again'
    }
    if (privateCell?.result) {
        return objectsEqual(variables, privateCell.result.inputs)
            ? 'Run privately in this session'
            : 'Stale: inputs changed since this private run'
    }
    if (stale) {
        return 'Stale: rerun this source'
    }
    if (output) {
        return 'Refreshed in this session'
    }
    return cell.type === 'component' && (cell.props.runId || cell.props.result)
        ? 'Saved notebook result'
        : 'No saved result'
}
