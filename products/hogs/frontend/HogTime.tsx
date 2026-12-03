import './hogChat.scss'

import { TZLabel } from 'lib/components/TZLabel'

export function HogTime({ time }: { time: string | number }): JSX.Element {
    return (
        <TZLabel
            time={typeof time === 'number' ? new Date(time).toISOString() : time}
            hoverOpenDelayMs={500}
            noStyles
            className="HogsTime"
        />
    )
}
