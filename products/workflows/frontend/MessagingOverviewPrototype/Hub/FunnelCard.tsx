// PROTOTYPE (throwaway): the stacked funnel for the selected messages, with the goal picked inline.
import { TIMEFRAME_LABEL, formatNumber, pct, projectStats } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { FunnelChart } from '../shared/FunnelChart'
import { usePrototypeState } from '../shared/PrototypeState'
import { GoalInline } from './GoalInline'

export function FunnelCard(): JSX.Element {
    const { visible, timeframe, goal, window } = usePrototypeState()
    const stats = projectStats(visible, timeframe, goal, window)
    return (
        <section
            className="flex h-full flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-project-funnel"
        >
            <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
                <div>
                    <h3 className="m-0 text-sm font-semibold">Sent to converted</h3>
                    <p className="m-0 text-xs text-secondary">
                        {visible.length === 0 ? 'No messages selected' : 'Every selected message'} in the{' '}
                        {TIMEFRAME_LABEL[timeframe]}, from send to <GoalInline />.
                    </p>
                </div>
                <div className="ml-auto flex gap-5 text-right">
                    <div title="Messages that left PostHog, against the previous period">
                        <div className="text-[11px] text-tertiary">Sent</div>
                        <div className="text-base font-semibold tabular-nums">
                            {formatNumber(stats.sent)} <Delta current={stats.sent} previous={stats.prevSent} />
                        </div>
                    </div>
                    <div title="Share of delivered messages with a click or tap">
                        <div className="text-[11px] text-tertiary">Click rate</div>
                        <div className="text-base font-semibold tabular-nums">
                            {pct(stats.clicked / Math.max(1, stats.delivered))}
                        </div>
                    </div>
                    <div title={`People who did ${goal} within ${window} days of a click`}>
                        <div className="text-[11px] text-tertiary">Converted</div>
                        <div className="text-base font-semibold tabular-nums text-success">
                            {formatNumber(stats.converted)}
                        </div>
                    </div>
                </div>
            </div>
            <FunnelChart series={stats.series} height={190} />
        </section>
    )
}
