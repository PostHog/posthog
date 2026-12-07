import { AlertTriangle } from 'lucide-react'
import type { ReactElement } from 'react'

import { cn } from '@posthog/mcp-ui'

import { LLMTraceKindGlyph } from './LLMTraceKindGlyph'
import { compactStatParts } from './traceFormat'
import { type TreeRow, treeRowIndentRem } from './traceTree'

export interface LLMTraceTreeProps {
    rows: TreeRow[]
    selectedId: string | null
    onSelect: (nodeId: string) => void
}

/** The trace's steps as the web tree shows them, every step expanded. */
export function LLMTraceTree({ rows, selectedId, onSelect }: LLMTraceTreeProps): ReactElement {
    return (
        <ul aria-label="Trace steps" className="m-0 flex list-none flex-col rounded-md border p-1">
            {rows.map(({ node, depth }) => {
                const isSelected = node.id === selectedId
                const stats = [...compactStatParts(node.stats).map((part) => part.text), node.model].filter(Boolean)
                return (
                    <li key={node.id}>
                        <button
                            type="button"
                            aria-current={isSelected ? 'true' : undefined}
                            onClick={() => onSelect(node.id)}
                            className={cn(
                                'flex w-full min-w-0 items-start gap-2 rounded py-1 pr-1.5 text-left hover:bg-muted pointer-coarse:min-h-11',
                                isSelected &&
                                    'bg-(--posthog-brand-blue)/10 shadow-[inset_3px_0_0_var(--posthog-brand-blue)] hover:bg-(--posthog-brand-blue)/15'
                            )}
                            // Depth is data, so the indent cannot be a static class.
                            style={{ paddingLeft: `${treeRowIndentRem(depth)}rem` }}
                        >
                            <span className="mt-0.5">
                                <LLMTraceKindGlyph kind={node.kind} />
                            </span>
                            <span className="flex min-w-0 flex-col">
                                <span
                                    className={cn(
                                        'flex min-w-0 items-center gap-1 text-sm',
                                        isSelected ? 'font-semibold' : 'font-medium',
                                        node.hasError && 'text-destructive-foreground'
                                    )}
                                >
                                    <span className="truncate">{node.name}</span>
                                    {node.hasError ? (
                                        <AlertTriangle className="size-3.5 shrink-0" role="img" aria-label="Error" />
                                    ) : null}
                                </span>
                                {stats.length > 0 ? (
                                    <span className="truncate font-mono text-xs text-muted-foreground">
                                        {stats.join(' · ')}
                                    </span>
                                ) : null}
                            </span>
                        </button>
                    </li>
                )
            })}
        </ul>
    )
}
