import { Maximize2 } from 'lucide-react'
import type { ReactElement, ReactNode } from 'react'

import { cn } from '@posthog/mcp-ui'
import { Badge } from '@posthog/quill'

const KIND_TONE = {
    Session: 'bg-(--posthog-brand-yellow)/20 text-(--posthog-brand-yellow-text)',
    Trace: 'bg-(--posthog-brand-blue)/12 text-(--posthog-brand-blue-text)',
}

/** The Session or Trace label, in the brand color the app gives that kind. */
export function LLMKindPill({ kind }: { kind: keyof typeof KIND_TONE }): ReactElement {
    return (
        <span className={cn('shrink-0 rounded-full px-2 py-0.5 text-xs font-semibold', KIND_TONE[kind])}>{kind}</span>
    )
}

export interface LLMSummaryCardProps {
    kind: 'Session' | 'Trace'
    title: string
    hasError?: boolean
    time?: string | null
    /** One line of totals under the title. */
    facts?: ReactNode
    onOpen: () => void
}

/** The inline card for a session or a trace. The whole card opens the full view in the side panel. */
export function LLMSummaryCard({ kind, title, hasError, time, facts, onOpen }: LLMSummaryCardProps): ReactElement {
    return (
        <div className="p-3">
            <button
                type="button"
                onClick={onOpen}
                className="group flex w-full cursor-pointer flex-col gap-1.5 rounded-lg border bg-background p-4 text-left transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 motion-reduce:transition-none"
            >
                <span className="flex w-full items-center gap-2">
                    <LLMKindPill kind={kind} />
                    {hasError ? <Badge variant="destructive">Error</Badge> : null}
                    {time ? <span className="truncate text-xs text-muted-foreground">{time}</span> : null}
                    <span className="ml-auto flex shrink-0 items-center gap-1 text-xs text-muted-foreground group-hover:text-(--posthog-brand-blue-text)">
                        <Maximize2 className="size-3.5" />
                        Open
                    </span>
                </span>
                <span className="line-clamp-2 text-base font-semibold ph-no-capture">{title}</span>
                {facts ? <span className="font-mono text-xs text-muted-foreground">{facts}</span> : null}
            </button>
        </div>
    )
}
