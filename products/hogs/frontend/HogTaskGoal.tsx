import './hogGoalTrend.scss'

import { IconFlag } from '@posthog/icons'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { HogGoalApi } from './generated/api.schemas'
import { HogGoalTrendChip } from './HogGoalTrendChip'
import { hogUrl } from './hogSections'

export function HogTaskGoal({ hog, goal }: { hog: string; goal: HogGoalApi | null }): JSX.Element {
    return (
        <p className="HogsTaskGoal">
            <IconFlag />
            {goal ? (
                <>
                    <span>For the goal</span>
                    <LinkPrimitive
                        className="HogsTaskGoal__link"
                        to={hogUrl(hog, 'mission', goal.id)}
                        data-attr="hogs-task-goal"
                    >
                        {goal.text}
                    </LinkPrimitive>
                    <HogGoalTrendChip goal={goal} hog={hog} />
                </>
            ) : (
                <span>For a goal that was removed</span>
            )}
        </p>
    )
}
