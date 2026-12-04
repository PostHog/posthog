// PROTOTYPE (throwaway): the project-wide stacked funnel for the filters on the page, with totals and lift.
import { GOALS, TIMEFRAME_LABEL, formatNumber, pct, projectStats } from '../prototypeData'
import { Delta } from './Delta'
import { FunnelChart } from './FunnelChart'
import { LiftLine } from './LiftLine'
import { usePrototypeState } from './PrototypeState'

export function ProjectFunnelCard({
    height = 170,
    title = 'Sent to converted',
    showLift = true,
    showTotals = true,
}: {
    height?: number
    title?: string
    showLift?: boolean
    showTotals?: boolean
}): JSX.Element {
    const { visible, timeframe, goal } = usePrototypeState()
    const stats = projectStats(visible, timeframe, goal)
    const goalLabel = GOALS.find((g) => g.value === goal)?.label ?? goal
    return (
        <section
            className="flex h-full flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-project-funnel"
        >
            <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
                <div>
                    <h3 className="m-0 text-sm font-semibold">{title}</h3>
                    <p className="m-0 text-xs text-secondary">
                        Every message in the {TIMEFRAME_LABEL[timeframe]}, from send to <code>{goalLabel}</code>.
                    </p>
                </div>
                {showTotals && (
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
                        <div title="People who did the goal within 7 days of clicking">
                            <div className="text-[11px] text-tertiary">Converted</div>
                            <div className="text-base font-semibold tabular-nums text-success">
                                {formatNumber(stats.converted)}
                            </div>
                        </div>
                    </div>
                )}
            </div>
            <FunnelChart series={stats.series} height={height} />
            {showLift && <LiftLine clicked={stats.liftClicked} noClick={stats.liftNoClick} goal={goalLabel} />}
        </section>
    )
}
