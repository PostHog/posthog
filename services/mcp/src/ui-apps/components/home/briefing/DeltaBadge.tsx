import { ArrowDown, ArrowUp, Minus } from 'lucide-react'

import { Badge } from '@posthog/quill'

import type { DeltaTone, MetricDelta } from './briefing-format'

const TONE_VARIANT: Record<DeltaTone, 'success' | 'destructive' | 'default'> = {
    good: 'success',
    bad: 'destructive',
    neutral: 'default',
}

export function DeltaBadge({ delta }: { delta: MetricDelta }): JSX.Element {
    const Icon = delta.direction === 'up' ? ArrowUp : delta.direction === 'down' ? ArrowDown : Minus
    return (
        <Badge variant={TONE_VARIANT[delta.tone]} className="tabular-nums" translate="no">
            <Icon data-icon="inline-start" aria-hidden />
            {delta.text}
        </Badge>
    )
}
