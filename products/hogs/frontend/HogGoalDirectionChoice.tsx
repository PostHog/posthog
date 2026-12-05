import './hogGoalTrend.scss'

import { IconArrowUpRight } from '@posthog/icons'
import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { DIRECTION_LABELS, type GoalDirection, goalDirection } from './hogGoalTrend'

export function HogGoalDirectionChoice({
    labelledBy,
    value,
    disabled,
    onChange,
}: {
    labelledBy: string
    value: GoalDirection
    disabled?: boolean
    onChange: (value: GoalDirection) => void
}): JSX.Element {
    return (
        <ToggleGroup
            aria-labelledby={labelledBy}
            value={[value]}
            onValueChange={(next: string[]) => {
                if (next[0]) {
                    onChange(goalDirection(next[0]))
                }
            }}
        >
            <ToggleGroupItem value="up" disabled={disabled} data-attr="hogs-goal-direction-up">
                <IconArrowUpRight />
                {DIRECTION_LABELS.up}
            </ToggleGroupItem>
            <ToggleGroupItem value="down" disabled={disabled} data-attr="hogs-goal-direction-down">
                <IconArrowUpRight className="HogsGoalArrowDown" />
                {DIRECTION_LABELS.down}
            </ToggleGroupItem>
        </ToggleGroup>
    )
}
