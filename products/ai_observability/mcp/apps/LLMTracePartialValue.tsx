import type { ReactElement } from 'react'

import { cn } from '@posthog/mcp-ui'

export interface LLMTracePartialValueProps {
    /** Whether the value was computed from only some of the trace's steps. */
    partial: boolean
    children: string
}

/** Marks a total that covers only some steps, as the web trace page's PartialTotal does. */
export function LLMTracePartialValue({ partial, children }: LLMTracePartialValueProps): ReactElement {
    return (
        <span
            className={cn('whitespace-nowrap', partial && 'cursor-help underline decoration-dotted')}
            title={
                partial
                    ? "Partial. Only some of this trace's steps were read, so this value covers those steps only."
                    : undefined
            }
        >
            {children}
        </span>
    )
}
