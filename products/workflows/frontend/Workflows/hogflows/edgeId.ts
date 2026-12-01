import type { HogFlowEdge } from './types'

export function getEdgeId(edge: HogFlowEdge): string {
    return `${edge.from}->${edge.to} ${edge.type} ${edge.index ?? ''}`.trim()
}
