import './hogChat.scss'

import { TZLabel } from 'lib/components/TZLabel'

export function HogTime({ time, popover = true }: { time: string | number; popover?: boolean }): JSX.Element {
    return (
        <TZLabel
            time={typeof time === 'number' ? new Date(time).toISOString() : time}
            hoverOpenDelayMs={500}
            showPopover={popover}
            noStyles
            className="HogsTime"
        />
    )
}
