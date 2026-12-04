import { useValues } from 'kea'

import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import type { CohortLogicProps } from 'scenes/cohorts/cohortEditLogic'

import type { CohortCriterionRealtimeApi } from '../generated/api.schemas'
import { cohortCriteriaRealtimeLogic, criterionPathKey } from './cohortCriteriaRealtimeLogic'

function dailyOnlyExplanation(reason: CohortCriterionRealtimeApi['reason']): string {
    switch (reason) {
        case 'action_criteria':
            return "This criterion is an action, which real-time cohorts can't match on. Use events instead."
        case 'includes_non_realtime_cohort':
            return "This criterion is a cohort that isn't real-time, so a cohort that includes it updates once a day."
        case 'unsupported_time_range':
            return "Real-time cohorts don't support this time range. Use a range of whole days back from today, such as the last 7 days."
        default:
            return "Real-time cohorts can't match this criterion, so a cohort that uses it updates once a day."
    }
}

/** Whether one criterion of the cohort being edited can update in real time, shown before the cohort is saved. */
export function CohortCriterionRealtimeTag({
    id,
    groupIndex,
    index,
}: {
    id: CohortLogicProps['id']
    groupIndex: number
    index: number
}): JSX.Element | null {
    const { criterionRealtimeByPath } = useValues(cohortCriteriaRealtimeLogic({ id }))
    const criterion = criterionRealtimeByPath[criterionPathKey([groupIndex, index])]
    if (!criterion) {
        return null
    }

    return criterion.realtime ? (
        <Tooltip title="This criterion can update in real time. A cohort is real-time only when all of its criteria can be.">
            <LemonTag type="muted" size="small" data-attr="cohort-criterion-realtime-tag">
                Real-time
            </LemonTag>
        </Tooltip>
    ) : (
        <Tooltip title={dailyOnlyExplanation(criterion.reason)}>
            <LemonTag type="warning" size="small" data-attr="cohort-criterion-daily-only-tag">
                Daily only
            </LemonTag>
        </Tooltip>
    )
}
