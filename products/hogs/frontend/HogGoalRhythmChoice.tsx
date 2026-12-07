import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { GOAL_PERIODS, type GoalPeriod, PERIOD_LABELS, goalPeriod } from './hogGoalTrend'

const AUTOMATIC = 'automatic'

export function HogGoalRhythmChoice({
    labelledBy,
    value,
    automatic,
    disabled,
    onChange,
}: {
    labelledBy: string
    value: GoalPeriod | null
    automatic?: boolean
    disabled?: boolean
    onChange: (value: GoalPeriod | null) => void
}): JSX.Element {
    return (
        <ToggleGroup
            aria-labelledby={labelledBy}
            className="HogsGoalRhythm"
            value={[value ?? AUTOMATIC]}
            onValueChange={(next: string[]) => {
                const picked = next[0]
                if (picked) {
                    onChange(picked === AUTOMATIC ? null : goalPeriod(picked))
                }
            }}
        >
            {automatic && (
                <ToggleGroupItem value={AUTOMATIC} disabled={disabled} data-attr="hogs-goal-rhythm-automatic">
                    Automatic
                </ToggleGroupItem>
            )}
            {GOAL_PERIODS.map((period) => (
                <ToggleGroupItem
                    key={period}
                    value={period}
                    disabled={disabled}
                    data-attr={`hogs-goal-rhythm-${period}`}
                >
                    {PERIOD_LABELS[period]}
                </ToggleGroupItem>
            ))}
        </ToggleGroup>
    )
}
