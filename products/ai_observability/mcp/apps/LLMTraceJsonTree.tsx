import { ChevronRight } from 'lucide-react'
import { type ReactElement, useState } from 'react'

import { cn } from '@posthog/mcp-ui'

// Opens the first two levels, as the web trace page's JSON tree does.
const OPEN_DEPTH = 2
// Entries per container shown at once, so a large array cannot mount thousands of rows.
const ENTRY_PAGE = 50

function JsonEntry({ label, value, depth }: { label: string | null; value: unknown; depth: number }): ReactElement {
    const isContainer = value !== null && typeof value === 'object'
    const [isOpen, setIsOpen] = useState(depth < OPEN_DEPTH)
    const [shownCount, setShownCount] = useState(ENTRY_PAGE)
    const name = label !== null ? <span className="text-muted-foreground">{label}: </span> : null

    if (!isContainer) {
        return (
            <div className="min-w-0 whitespace-pre-wrap break-words">
                {name}
                <span className={typeof value === 'string' ? undefined : 'text-[var(--posthog-trace-kind-span)]'}>
                    {typeof value === 'string' ? `"${value}"` : String(value)}
                </span>
            </div>
        )
    }

    const entries = Object.entries(value)
    const hiddenCount = entries.length - shownCount
    const size = Array.isArray(value) ? `[${entries.length}]` : `{${entries.length}}`
    return (
        <div className="min-w-0">
            <button
                type="button"
                aria-expanded={isOpen}
                onClick={() => setIsOpen(!isOpen)}
                className="inline-flex items-center gap-0.5 rounded text-left hover:bg-muted"
            >
                <ChevronRight
                    className={cn(
                        'size-3 shrink-0 transition-transform motion-reduce:transition-none',
                        isOpen && 'rotate-90'
                    )}
                />
                {name}
                <span className="text-muted-foreground">{size}</span>
            </button>
            {/* Children render only when open, so a large closed value costs nothing. */}
            {isOpen ? (
                <div className="border-l pl-3 ml-1.5">
                    {entries.slice(0, shownCount).map(([key, child]) => (
                        <JsonEntry key={key} label={key} value={child} depth={depth + 1} />
                    ))}
                    {hiddenCount > 0 ? (
                        <button
                            type="button"
                            onClick={() => setShownCount(shownCount + ENTRY_PAGE)}
                            className="rounded text-left text-muted-foreground hover:bg-muted"
                        >
                            Show {Math.min(hiddenCount, ENTRY_PAGE)} more of {hiddenCount}
                        </button>
                    ) : null}
                </div>
            ) : null}
        </div>
    )
}

export interface LLMTraceJsonTreeProps {
    value: unknown
}

/** A small read-only JSON tree, written here so the app carries no JSON viewer library. */
export function LLMTraceJsonTree({ value }: LLMTraceJsonTreeProps): ReactElement {
    return (
        <div className="min-w-0 font-mono text-xs ph-no-capture">
            <JsonEntry label={null} value={value} depth={0} />
        </div>
    )
}
