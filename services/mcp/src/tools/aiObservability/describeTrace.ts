import type { TraceApi } from 'products/ai_observability/frontend/generated/api.schemas'
import { compactStatParts, statParts } from 'products/ai_observability/mcp/apps/traceFormat'
import { flattenTree } from 'products/ai_observability/mcp/apps/traceTree'

/** The most steps the text lists, matching what the app renders. */
export const MAX_DESCRIBED_STEPS = 300

const KIND_LETTERS = { trace: 'T', span: 'S', generation: 'G', embedding: 'E' } as const

/**
 * The text a model reads for a trace: one summary line and an outline of the tree with each step's id,
 * so it can call llma-trace-node-get without the UI.
 */
export function describeTrace(trace: TraceApi): string {
    const rows = flattenTree(trace.tree)
    const totals = statParts(trace.totals)
        .map((part) => part.text)
        .join(' · ')
    const summary = [
        trace.name ?? 'Untitled trace',
        `${rows.length} ${rows.length === 1 ? 'step' : 'steps'}`,
        trace.errorCount > 0 ? `${trace.errorCount} ${trace.errorCount === 1 ? 'error' : 'errors'}` : null,
        totals || null,
        trace.person ? `person ${trace.person.distinctId}` : null,
    ]
        .filter(Boolean)
        .join(' · ')
    const outline = rows.slice(0, MAX_DESCRIBED_STEPS).map(({ node, depth }) => {
        const stats = [...compactStatParts(node.stats).map((part) => part.text), node.model].filter(Boolean)
        return `${'  '.repeat(depth)}- [${KIND_LETTERS[node.kind]}] ${node.name}${node.hasError ? ' (error)' : ''}${stats.length ? ` · ${stats.join(' · ')}` : ''} · id: ${node.id}`
    })
    const hidden = rows.length - outline.length
    return [
        `Trace ${trace.id} at ${trace.createdAt}: ${summary}`,
        ...outline,
        ...(hidden > 0 ? [`… and ${hidden} more steps. Open the trace in PostHog to see them all.`] : []),
    ].join('\n')
}
