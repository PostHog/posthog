import './hogKnowledge.scss'

import { useActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import type { HogGoalApi } from './generated/api.schemas'
import { hogGoalCheckLogic } from './hogGoalCheckLogic'
import { lastChecked } from './hogGoalTrend'
import { HogTime } from './HogTime'

export function HogGoalCheck({
    project,
    hog,
    goals,
}: {
    project: number
    hog: string
    goals: HogGoalApi[]
}): JSX.Element {
    const { checking } = useValues(hogGoalCheckLogic({ project, hog }))
    const { checkGoals } = useActions(hogGoalCheckLogic({ project, hog }))
    const checkedAt = lastChecked(goals)
    const measurable = goals.some((goal) => !!goal.insight)
    return (
        <span className="HogsGoalCheck">
            {checkedAt && (
                <span className="HogsGoalCheck__when">
                    Checked <HogTime time={checkedAt} />
                </span>
            )}
            <Button
                size="sm"
                variant="link-muted"
                className="HogsInlineAction"
                disabled={checking}
                disabledReason={measurable ? undefined : 'Link an insight to a goal first'}
                data-attr="hogs-goals-check"
                onClick={checkGoals}
            >
                {checking ? 'Checking' : 'Check now'}
            </Button>
        </span>
    )
}
