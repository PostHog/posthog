import { useValues } from 'kea'

import { LemonSkeleton, Tooltip } from '@posthog/lemon-ui'

import { teamLogic } from 'scenes/teamLogic'

import { selfDrivingSpendLogic } from '../../logics/selfDrivingSpendLogic'
import { RecordedSpend } from './RecordedSpend'

export function ScoutSpendLabel({
    skillName,
    withAverage = false,
}: {
    skillName: string
    withAverage?: boolean
}): JSX.Element | null {
    const { currentTeamId } = useValues(teamLogic)
    const logic = selfDrivingSpendLogic({ teamId: currentTeamId ?? 0 })
    const { overview, spendByScout, averageSpendByScout, failed } = useValues(logic)

    if (failed) {
        return (
            <Tooltip title="Couldn't load usage. Refresh the page to try again.">
                <span className="text-xs text-muted">Usage unavailable</span>
            </Tooltip>
        )
    }
    if (!overview) {
        return <LemonSkeleton className="h-3 w-32" />
    }
    const total = spendByScout.get(skillName)
    // A scout with no runs in the window has no average, so its row shows the total alone.
    const showAverage = withAverage && averageSpendByScout.has(skillName)
    return (
        <span className="inline-flex flex-wrap items-center gap-x-1 text-xs text-secondary" data-attr="scout-spend">
            {showAverage && (
                <>
                    <RecordedSpend
                        amount={averageSpendByScout.get(skillName) ?? null}
                        description="Average usage across runs with recorded amounts in the last 30 days."
                    />
                    <span>avg per run ·</span>
                </>
            )}
            <RecordedSpend amount={total === undefined ? 0 : total} />
            <span>used · last 30 days</span>
        </span>
    )
}
