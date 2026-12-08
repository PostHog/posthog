import type { ReactElement } from 'react'

import { cn } from '@posthog/mcp-ui'

import type { TraceTimelineRowApi } from '../../frontend/generated/api.schemas'
import { LLMTraceKindGlyph } from './LLMTraceKindGlyph'
import { formatLatencyMs } from './traceFormat'
import { treeRowIndentRem } from './traceTree'

export interface LLMTraceTimelineProps {
    rows: TraceTimelineRowApi[]
    totalMs: number
    selectedId: string | null
    onSelect: (nodeId: string) => void
}

/** The trace's steps on one time axis, as the web trace page's Timeline mode draws them. */
export function LLMTraceTimeline({ rows, totalMs, selectedId, onSelect }: LLMTraceTimelineProps): ReactElement {
    const total = Math.max(totalMs, 1)
    return (
        <div className="flex flex-col rounded-md border text-sm" role="list" aria-label="Trace timeline">
            <div className="grid grid-cols-[minmax(8rem,14rem)_1fr] gap-2 px-2 py-1 font-mono text-xs text-muted-foreground">
                <span className="font-sans font-semibold">Step</span>
                <span className="flex justify-between">
                    <span>0ms</span>
                    <span>{formatLatencyMs(totalMs)}</span>
                </span>
            </div>
            {rows.map((row) => {
                const start = (row.startMs / total) * 100
                const width = row.durationMs !== null ? (row.durationMs / total) * 100 : 0
                const kindColor = `var(--posthog-trace-kind-${row.kind})`
                return (
                    <button
                        key={row.id}
                        type="button"
                        role="listitem"
                        onClick={() => onSelect(row.id)}
                        className={cn(
                            'grid grid-cols-[minmax(8rem,14rem)_1fr] items-center gap-2 border-t px-2 py-1 text-left hover:bg-muted pointer-coarse:min-h-11',
                            row.id === selectedId && 'bg-muted'
                        )}
                    >
                        <span
                            className="flex min-w-0 items-center gap-1.5"
                            // Depth is data, so the indent cannot be a static class.
                            style={{ paddingLeft: `${treeRowIndentRem(row.depth) - 0.375}rem` }}
                        >
                            <LLMTraceKindGlyph kind={row.kind} />
                            <span className={cn('truncate', row.hasError && 'text-destructive-foreground')}>
                                {row.name}
                            </span>
                        </span>
                        <span className="relative h-5">
                            <span
                                className="absolute inset-y-0.5 min-w-0.5 overflow-hidden whitespace-nowrap rounded border px-1 font-mono text-[10px] leading-4"
                                // Position and size are data, so they cannot be static classes.
                                style={{
                                    left: `${start}%`,
                                    width: `${width}%`,
                                    backgroundColor: `color-mix(in srgb, ${kindColor} 20%, transparent)`,
                                    borderColor: `color-mix(in srgb, ${kindColor} 60%, transparent)`,
                                }}
                            >
                                {row.durationMs !== null ? formatLatencyMs(row.durationMs) : null}
                            </span>
                        </span>
                    </button>
                )
            })}
        </div>
    )
}
