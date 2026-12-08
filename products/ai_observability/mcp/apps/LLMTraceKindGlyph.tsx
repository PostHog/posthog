import type { ReactElement } from 'react'

import { cn } from '@posthog/mcp-ui'

import type { TraceNodeKindEnumApi } from '../../frontend/generated/api.schemas'

const KINDS: Record<TraceNodeKindEnumApi, { letter: string; label: string }> = {
    trace: { letter: 'T', label: 'Trace' },
    span: { letter: 'S', label: 'Span' },
    generation: { letter: 'G', label: 'Generation' },
    embedding: { letter: 'E', label: 'Embedding' },
}

export interface LLMTraceKindGlyphProps {
    kind: TraceNodeKindEnumApi
    size?: 'small' | 'medium'
}

export function LLMTraceKindGlyph({ kind, size = 'small' }: LLMTraceKindGlyphProps): ReactElement {
    const { letter, label } = KINDS[kind]
    return (
        <span
            role="img"
            aria-label={label}
            title={label}
            className={cn(
                'inline-flex shrink-0 items-center justify-center rounded font-semibold text-white',
                size === 'small' ? 'size-4 text-[10px]' : 'size-5 text-xs'
            )}
            style={{ backgroundColor: `var(--posthog-trace-kind-${kind})` }}
        >
            {letter}
        </span>
    )
}
