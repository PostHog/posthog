// PROTOTYPE (throwaway): Variant C's hero. The funnel over time, the funnel by step, and the lift sentence.
import { GOALS, TIMEFRAME_LABEL, formatNumber, projectStats } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { FunnelChart } from '../shared/FunnelChart'
import { FunnelSteps, funnelSteps } from '../shared/FunnelSteps'
import { LiftLine } from '../shared/LiftLine'
import { usePrototypeState } from '../shared/PrototypeState'

export function PulseHero(): JSX.Element {
    const { visible, timeframe, goal, channel } = usePrototypeState()
    const stats = projectStats(visible, timeframe, goal)
    const goalLabel = GOALS.find((g) => g.value === goal)?.label ?? goal
    return (
        <section
            className="flex flex-col gap-4 rounded-lg border bg-surface-primary p-5"
            data-attr="messaging-pulse-hero"
        >
            <div className="flex flex-wrap items-end gap-x-6 gap-y-1">
                <div>
                    <h2 className="m-0 text-lg font-semibold">Did your messages activate people?</h2>
                    <p className="m-0 text-sm text-secondary">
                        {formatNumber(stats.sent)} messages sent in the {TIMEFRAME_LABEL[timeframe]}{' '}
                        <Delta current={stats.sent} previous={stats.prevSent} />, and{' '}
                        <strong className="text-success">{formatNumber(stats.converted)}</strong> people did{' '}
                        <code>{goalLabel}</code> after clicking.
                    </p>
                </div>
            </div>
            <div className="grid gap-6 @min-[72rem]/main-content:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                <FunnelChart series={stats.series} height={200} />
                <div className="flex flex-col gap-3">
                    <FunnelSteps steps={funnelSteps(stats, goalLabel, channel)} compact />
                    <LiftLine clicked={stats.liftClicked} noClick={stats.liftNoClick} goal={goalLabel} />
                </div>
            </div>
        </section>
    )
}
