// PROTOTYPE (throwaway): the step-by-step funnel, in the shape of the Transactional email Impact tab.
import { Tooltip } from '@posthog/lemon-ui'

import { MessageChannel, formatNumber } from '../prototypeData'

export interface FunnelStep {
    label: string
    value: number
    help: string
    converted?: boolean
}

export function funnelSteps(
    totals: { sent: number; delivered: number; opened: number; clicked: number; visited: number; converted: number },
    goal: string,
    channel: MessageChannel | 'all'
): FunnelStep[] {
    if (channel === 'push') {
        return [
            {
                label: 'Sent',
                value: totals.sent,
                help: 'Accepted by Apple or Google. They don’t confirm the phone got it.',
            },
            { label: 'Opened', value: totals.opened, help: 'People who tapped the notification.' },
            { label: 'Visited', value: totals.visited, help: 'Taps that opened a screen we could track.' },
            {
                label: 'Converted',
                value: totals.converted,
                help: `People who did ${goal} within 7 days of tapping.`,
                converted: true,
            },
        ]
    }
    return [
        { label: 'Sent', value: totals.sent, help: 'Messages that left PostHog.' },
        { label: 'Delivered', value: totals.delivered, help: 'Accepted by the inbox provider or by Apple or Google.' },
        { label: 'Opened', value: totals.opened, help: 'Emails opened plus pushes tapped. Some inboxes hide opens.' },
        { label: 'Clicked', value: totals.clicked, help: 'People who clicked a link or tapped a push.' },
        { label: 'Visited', value: totals.visited, help: 'Clicks that landed on a page with PostHog installed.' },
        {
            label: 'Converted',
            value: totals.converted,
            help: `People who did ${goal} within 7 days of clicking.`,
            converted: true,
        },
    ]
}

export function FunnelSteps({ steps, compact = false }: { steps: FunnelStep[]; compact?: boolean }): JSX.Element {
    const top = Math.max(1, steps[0]?.value ?? 1)
    return (
        <div className="grid gap-2" style={{ gridTemplateColumns: `repeat(${steps.length}, minmax(0, 1fr))` }}>
            {steps.map((step, index) => {
                const previous = index > 0 ? steps[index - 1] : null
                return (
                    <Tooltip key={step.label} title={step.help}>
                        <div className="flex min-w-0 flex-col gap-1">
                            <div
                                className={`relative overflow-hidden rounded bg-surface-secondary ${compact ? 'h-14' : 'h-24'}`}
                            >
                                <div
                                    className={`absolute inset-x-0 bottom-0 rounded ${step.converted ? 'bg-success' : 'bg-accent'}`}
                                    style={{ height: `${Math.max(2, (step.value / top) * 100)}%` }}
                                />
                            </div>
                            <div className="truncate text-xs text-secondary">{step.label}</div>
                            <div className="text-base font-semibold tabular-nums">{formatNumber(step.value)}</div>
                            {previous && (
                                <div className="truncate text-[11px] text-tertiary">
                                    {previous.value ? Math.round((step.value / previous.value) * 100) : 0}%
                                    {compact ? '' : ` of ${previous.label.toLowerCase()}`}
                                </div>
                            )}
                        </div>
                    </Tooltip>
                )
            })}
        </div>
    )
}
