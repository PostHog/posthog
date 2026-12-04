// PROTOTYPE (throwaway): a greyed preview of the funnel and Replay Vision that lights up after the first send.
import { IconSparkles } from '@posthog/icons'

import { MESSAGES, projectStats } from '../prototypeData'
import { FunnelChart } from './FunnelChart'
import { usePrototypeState } from './PrototypeState'

export function WaitingPreview({ height = 140 }: { height?: number }): JSX.Element {
    const { goal } = usePrototypeState()
    const sample = projectStats(MESSAGES, '30d', goal)
    return (
        <div className="grid gap-3 @min-[56rem]/main-content:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <section className="relative overflow-hidden rounded-lg border bg-surface-primary p-4">
                <h3 className="m-0 text-sm font-semibold">Sent to converted</h3>
                <p className="m-0 mb-2 text-xs text-secondary">
                    Each step from send to <code>{goal}</code>, over time. This is sample data.
                </p>
                <FunnelChart series={sample.series} height={height} showLegend={false} muted />
                <div className="absolute inset-0 flex items-center justify-center">
                    <span className="rounded-full border bg-surface-primary px-3 py-1 text-xs font-medium shadow">
                        Lights up after your first send
                    </span>
                </div>
            </section>
            <section className="flex flex-col gap-2 rounded-lg border border-dashed bg-surface-primary p-4">
                <div className="flex items-center gap-2">
                    <IconSparkles className="text-[var(--data-color-2)]" />
                    <h3 className="m-0 text-sm font-semibold">What people did after clicking</h3>
                </div>
                <p className="m-0 text-xs text-secondary">
                    Replay Vision watches the sessions that start from a click and groups what people did, like “reached
                    the goal” or “left within 10 seconds”.
                </p>
                <div className="mt-auto flex flex-col gap-1.5 opacity-50">
                    {[
                        'Reached the goal in the same session',
                        'Compared plans, then left',
                        'Left within 10 seconds',
                    ].map((label, i) => (
                        <div key={label} className="flex items-center gap-2 text-xs">
                            <div
                                className="h-1.5 rounded bg-[var(--data-color-2)]"
                                style={{ width: `${40 - i * 10}%` }}
                            />
                            {label}
                        </div>
                    ))}
                </div>
            </section>
        </div>
    )
}
