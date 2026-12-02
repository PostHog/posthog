import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'
import {
    buildNotebookDependencyGraph,
    collectDependencyNodeIds,
    type NotebookDependencyNode,
} from 'scenes/notebooks/Nodes/notebookNodeContent'
import { buildMarkdownNotebookContent } from 'scenes/notebooks/Notebook/markdownNotebookV2'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { appSourceCells } from './notebookAppLayout'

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
