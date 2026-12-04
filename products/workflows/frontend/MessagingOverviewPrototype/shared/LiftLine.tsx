// PROTOTYPE (throwaway): the activation lift sentence, worded like the Impact tab's lift line.
import { IconInfo } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import { GOAL_WINDOW_DAYS, liftLabel, pct } from '../prototypeData'

export function LiftLine({
    clicked,
    noClick,
    goal,
    action = 'clicked',
}: {
    clicked: number
    noClick: number
    goal: string
    action?: 'clicked' | 'tapped'
}): JSX.Element {
    const lift = liftLabel(clicked, noClick)
    return (
        <p className="m-0 text-sm text-secondary">
            <strong className="text-primary">{pct(clicked, 0)}</strong> of people who {action} did{' '}
            <code className="text-primary">{goal}</code> within {GOAL_WINDOW_DAYS} days, against{' '}
            <strong className="text-primary">{pct(noClick, 0)}</strong> of people who got it and didn’t
            {lift && (
                <>
                    {' '}
                    (<strong className="text-success">{lift}</strong>)
                </>
            )}
            .{' '}
            <Tooltip title="People who click are often more likely to convert anyway, so the message may not be what caused it. Compare messages against each other rather than reading this as proof.">
                <span className="inline-flex cursor-help items-center gap-0.5 text-xs text-tertiary underline decoration-dotted">
                    <IconInfo /> How to read this
                </span>
            </Tooltip>
        </p>
    )
}
