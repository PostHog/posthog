import type { TraceNodeApi } from '../../frontend/generated/api.schemas'

export interface TreeRow {
    node: TraceNodeApi
    depth: number
}

/** The tree's steps in reading order, each with its depth. The web tree has no collapsed steps, so every step shows. */
export function flattenTree(nodes: TraceNodeApi[], depth = 0): TreeRow[] {
    return nodes.flatMap((node) => [{ node, depth }, ...flattenTree(node.children, depth + 1)])
}

/** The indent of a tree row, as the web tree row sets it. */
export function treeRowIndentRem(depth: number): number {
    return 0.375 + depth * 0.75
}
