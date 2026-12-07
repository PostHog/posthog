import './hogChat.scss'

import { useEffect, useState } from 'react'

import { TZLabel } from 'lib/components/TZLabel'

export function HogTime({ time, popover = true }: { time: string | number; popover?: boolean }): JSX.Element {
    const at = typeof time === 'number' ? time : Date.parse(time)
    const [ahead, setAhead] = useState(() => at > Date.now())
    useEffect(() => {
        const wait = at - Date.now()
        setAhead(wait > 0)
        if (wait <= 0) {
            return
        }
        const timer = window.setTimeout(() => setAhead(false), Math.min(wait + 50, 2 ** 31 - 1))
        return () => window.clearTimeout(timer)
    }, [at])
    return (
        <TZLabel
            time={typeof time === 'number' ? new Date(time).toISOString() : time}
            hoverOpenDelayMs={500}
            showPopover={popover}
            noStyles
            className="HogsTime"
        >
            {ahead ? <span className="HogsTime">just now</span> : undefined}
        </TZLabel>
    )
}
